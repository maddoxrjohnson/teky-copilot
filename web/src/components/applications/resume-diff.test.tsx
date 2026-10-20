import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { diffResume, findTailorReport } from "@/lib/resume-diff";
import { makeEvent, makeMasterResume, makeResumeVersion } from "@/test/fixtures";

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
        { id: "acme-latency", text: "Cut p99 latency by 40%", tags: [] },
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
      bullets: [
        { id: "teky-agent", text: "Built a job search agent", tags: [] },
        { id: "teky-pdf", text: "Compiled resumes with LaTeX", tags: [] },
      ],
    },
  ],
});

// Tailoring ranked the project above the internship and reworded one bullet in each.
const version = makeResumeVersion({
  source_fact_ids: ["teky-agent", "acme-oncall", "acme-latency"],
  verified: false,
});

const report = findTailorReport(
  [
    makeEvent({ kind: "created" }),
    makeEvent({
      kind: "resume_tailored",
      payload: {
        resume_version_id: version.id,
        rewritten: ["teky-agent", "acme-latency"],
        reverted: ["acme-oncall"],
        dropped_fact_ids: ["teky-pdf", "cafe-latte"],
        dropped_entry_ids: ["exp-cafe"],
        missing_from_pdf: ["acme-latency"],
        violations: [{ fact_id: "acme-oncall", kind: "added_claim", detail: "said 'led'" }],
      },
    }),
  ],
  version.id,
);

describe("diffResume", () => {
  it("orders entries and bullets the way tailoring ranked them", () => {
    const entries = diffResume(master, version, report);

    expect(entries.map((e) => [e.id, e.change])).toEqual([
      ["proj-teky", "included"],
      ["exp-acme", "included"],
      ["exp-cafe", "cut"],
    ]);
    expect(entries[1].bullets.map((b) => [b.id, b.change])).toEqual([
      ["acme-oncall", "reverted"],
      ["acme-latency", "reworded"],
      ["acme-docs", "unused"],
    ]);
    expect(entries[0].bullets.map((b) => b.change)).toEqual(["reworded", "cut"]);
    expect(entries[1].bullets[0].violations).toEqual(["added_claim: said 'led'"]);
  });

  it("without a report, only tells used facts from unused ones", () => {
    const entries = diffResume(master, version, null);
    const changes = entries.flatMap((e) => e.bullets.map((b) => b.change));
    expect(new Set(changes)).toEqual(new Set(["kept", "unused"]));
    expect(entries.find((e) => e.id === "exp-cafe")?.change).toBe("unused");
  });

  it("ignores reports for other versions", () => {
    expect(
      findTailorReport([makeEvent({ kind: "resume_tailored", payload: {} })], version.id),
    ).toBeNull();
  });
});

describe("ResumeDiff", () => {
  it("marks rewrites, cuts and unreadable bullets", () => {
    render(<ResumeDiff entries={diffResume(master, version, report)} report={report} />);

    const latency = screen.getByText("Cut p99 latency by 40%").closest("li")!;
    expect(within(latency).getByText("Reworded")).toBeInTheDocument();
    expect(within(latency).getByText("Not readable in PDF")).toBeInTheDocument();

    const compiled = screen.getByText("Compiled resumes with LaTeX").closest("li")!;
    expect(compiled).toHaveAttribute("data-change", "cut");
    expect(within(compiled).getByText("Cut to fit one page")).toBeInTheDocument();

    expect(screen.getByText("Whole entry cut to fit one page")).toBeInTheDocument();
    expect(screen.getByText(/doesn’t return the tailored wording/)).toBeInTheDocument();
    expect(screen.getByText("2 reworded")).toBeInTheDocument();
    expect(screen.getByText("2 cut to fit one page")).toBeInTheDocument();
  });

  it("explains what it can't tell without a tailoring report", () => {
    render(<ResumeDiff entries={diffResume(master, version, null)} report={null} />);
    expect(screen.getByText(/No tailoring report was found/)).toBeInTheDocument();
    expect(screen.getByText("1 entry not used for this job")).toBeInTheDocument();
  });
});
