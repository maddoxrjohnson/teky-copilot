import type {
  Application,
  Company,
  Event,
  Health,
  Job,
  JobDetail,
  MasterResume,
  OutreachDraft,
  Page,
  ResumeVersion,
  ReviewItem,
} from "@/lib/api/types";

const NOW = "2026-10-20T12:00:00Z";
let seq = 0;

function uuid() {
  seq += 1;
  return `00000000-0000-4000-8000-${seq.toString().padStart(12, "0")}`;
}

export function page<T>(items: T[], overrides: Partial<Page<T>> = {}): Page<T> {
  return { items, total: items.length, limit: 50, offset: 0, ...overrides };
}

export function makeHealth(overrides: Partial<Health> = {}): Health {
  return { status: "ok", version: "0.1.0", database: true, ...overrides };
}

export function makeReviewItem(overrides: Partial<ReviewItem> = {}): ReviewItem {
  return {
    id: uuid(),
    kind: "application",
    status: "pending",
    subject_id: uuid(),
    reason: null,
    notes: null,
    created_at: NOW,
    resolved_at: null,
    ...overrides,
  };
}

export function makeJob(overrides: Partial<Job> = {}): Job {
  return {
    id: uuid(),
    company_id: uuid(),
    title: "Software Engineer",
    location: "Remote",
    workplace: "remote",
    apply_url: "https://example.com/jobs/1",
    ats_provider: null,
    ats_job_id: null,
    posted_at: NOW,
    closed_at: null,
    fit_score: 0.8,
    created_at: NOW,
    ...overrides,
  };
}

export function makeApplication(overrides: Partial<Application> = {}): Application {
  return {
    id: uuid(),
    job_id: uuid(),
    status: "pending_review",
    channel: "ats",
    resume_version_id: null,
    answers: {},
    failure_reason: null,
    submitted_at: null,
    created_at: NOW,
    updated_at: NOW,
    ...overrides,
  };
}

export function makeOutreachDraft(overrides: Partial<OutreachDraft> = {}): OutreachDraft {
  return {
    id: uuid(),
    contact_id: uuid(),
    application_id: null,
    channel: "email",
    status: "draft",
    subject: "Hello",
    body: "Hi there",
    scheduled_for: null,
    sent_at: null,
    created_at: NOW,
    updated_at: NOW,
    ...overrides,
  };
}

export function makeCompany(overrides: Partial<Company> = {}): Company {
  return {
    id: uuid(),
    name: "Acme",
    domain: "acme.com",
    ats_provider: "greenhouse",
    ats_slug: "acme",
    careers_url: "https://acme.com/careers",
    created_at: NOW,
    ...overrides,
  };
}

export function makeJobDetail(overrides: Partial<JobDetail> = {}): JobDetail {
  const company = overrides.company ?? makeCompany();
  return {
    ...makeJob({ company_id: company.id }),
    description: "Build things.",
    company,
    sources: [
      {
        source: "linkedin",
        external_id: "123",
        url: "https://linkedin.com/jobs/view/123",
        seen_at: NOW,
        raw: {},
      },
    ],
    ...overrides,
  };
}

export function makeMasterResume(overrides: Partial<MasterResume> = {}): MasterResume {
  return {
    contact: {
      name: "Maddox",
      email: "maddox@example.com",
      phone: null,
      location: null,
      links: [],
    },
    education: [],
    experience: [
      {
        id: "exp-acme",
        org: "Acme",
        role: "Software Engineer Intern",
        location: null,
        start: "May 2025",
        end: "Aug 2025",
        bullets: [
          { id: "acme-latency", text: "Cut p99 latency by 40%", tags: ["perf"] },
          { id: "acme-oncall", text: "Ran the on-call rotation", tags: [] },
        ],
      },
    ],
    projects: [],
    skills: { Languages: ["TypeScript", "Python"] },
    extras: {},
    ...overrides,
  };
}

let eventSeq = 0;

export function makeEvent(overrides: Partial<Event> = {}): Event {
  eventSeq += 1;
  return {
    id: eventSeq,
    entity_type: "application",
    entity_id: uuid(),
    kind: "created",
    payload: {},
    created_at: NOW,
    ...overrides,
  };
}

export function makeResumeVersion(overrides: Partial<ResumeVersion> = {}): ResumeVersion {
  return {
    id: uuid(),
    job_id: null,
    source_fact_ids: [],
    verified: true,
    created_at: NOW,
    updated_at: NOW,
    ...overrides,
  };
}
