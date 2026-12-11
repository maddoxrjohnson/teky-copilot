import type {
  Analytics,
  AppSettings,
  Application,
  ApplicationDetail,
  ApplicationSubject,
  Company,
  Event,
  FormAnswer,
  FormField,
  Health,
  Job,
  JobDetail,
  MasterResume,
  OutreachDraft,
  OutreachSubject,
  Page,
  Preferences,
  PreparedForm,
  Profile,
  ProfileDraft,
  RankedContact,
  RateJob,
  ResumeImport,
  ResumeVersion,
  ReviewItem,
  SavedQuestion,
  SavedQuestions,
  TailoredSnapshot,
  ThreadStatus,
} from "@/lib/api/types";

const NOW = "2026-10-20T12:00:00Z";
/** The company every made-up application's job belongs to, so its people can be mocked. */
export const COMPANY_ID = "00000000-0000-4000-8000-c0c0c0c0c0c0";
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

/** The subject defaults to one matching the item's kind and subject_id. */
export function makeReviewItem(overrides: Partial<ReviewItem> = {}): ReviewItem {
  const kind = overrides.kind ?? "application";
  const subjectId = overrides.subject_id ?? uuid();
  return {
    id: uuid(),
    kind,
    status: "pending",
    subject_id: subjectId,
    reason: null,
    notes: null,
    created_at: NOW,
    resolved_at: null,
    subject:
      kind === "outreach"
        ? makeOutreachSubject({ draft_id: subjectId })
        : makeApplicationSubject({ application_id: subjectId }),
    ...overrides,
  };
}

export function makeApplicationSubject(
  overrides: Partial<ApplicationSubject> = {},
): ApplicationSubject {
  return {
    type: "application",
    application_id: uuid(),
    job_id: uuid(),
    job_title: "Software Engineer",
    company_name: "Acme",
    channel: "ats",
    fit_score: 0.8,
    status: "pending_review",
    resume_version_id: uuid(),
    form: null,
    ...overrides,
  };
}

export function makeOutreachSubject(overrides: Partial<OutreachSubject> = {}): OutreachSubject {
  return {
    type: "outreach",
    draft_id: uuid(),
    contact_id: uuid(),
    contact_name: "Sam Rivera",
    company_name: "Acme",
    channel: "email",
    subject: "Hello",
    to_email: "sam@acme.example",
    status: "pending_review",
    approval_blocker: null,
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
    fit_provisional: false,
    has_description: true,
    description_source: "ats",
    created_at: NOW,
    platforms: [],
    ...overrides,
  };
}

export function makeRateJob(overrides: Partial<RateJob> = {}): RateJob {
  return {
    ...makeJob(),
    company_name: "Acme",
    description: "Build and run the services behind the product.",
    reasons: ["Matches your stack"],
    red_flags: [],
    ...overrides,
  };
}

export function makeApplication(overrides: Partial<Application> = {}): Application {
  const jobId = overrides.job_id ?? uuid();
  return {
    id: uuid(),
    job_id: jobId,
    job: {
      id: jobId,
      title: "Software Engineer",
      company_id: COMPANY_ID,
      company_name: "Acme",
      location: "Remote",
      apply_url: "https://example.com/jobs/1",
      fit_score: 0.8,
    },
    status: "pending_review",
    channel: "ats",
    resume_version_id: null,
    resume_mode: null,
    failure_reason: null,
    submitted_at: null,
    applied_at: null,
    submit_live: false,
    handed_off_at: null,
    sent_to_chrome: false,
    captcha_held: false,
    chrome_only: false,
    outcome: "none",
    outcome_at: null,
    practice: false,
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
    kind: "recruiter_email",
    status: "draft",
    subject: "Hello",
    body: "Hi there",
    to_email: "sam@acme.example",
    to_name: "Sam Rivera",
    fact_ids: [],
    violations: [],
    follow_up_of_id: null,
    scheduled_for: null,
    sent_at: null,
    replied_at: null,
    bounced_at: null,
    failure_reason: null,
    created_at: NOW,
    updated_at: NOW,
    recipient: {
      contact_id: overrides.contact_id ?? uuid(),
      full_name: "Sam Rivera",
      title: "Recruiter",
      email: "sam@acme.example",
      email_status: "likely",
      linkedin_url: null,
      company_name: "Acme",
    },
    ...overrides,
  };
}

export function makeThreadStatus(overrides: Partial<ThreadStatus> = {}): ThreadStatus {
  return {
    draft_id: uuid(),
    status: "sent",
    gmail_thread_id: "thread-1",
    sent_at: NOW,
    replied_at: null,
    bounced_at: null,
    thread_checked_at: NOW,
    follow_up: null,
    send_blocker: null,
    ...overrides,
  };
}

export function makeContact(overrides: Partial<RankedContact> = {}): RankedContact {
  return {
    id: uuid(),
    company_id: COMPANY_ID,
    full_name: "Priya Raman",
    title: "Technical Recruiter",
    team: null,
    kind: "recruiter",
    email: "priya@acme.example",
    email_status: "likely",
    email_confidence: 0.8,
    linkedin_url: null,
    github_login: null,
    source: "team_page",
    source_url: "https://acme.example/team",
    confidence: 0.8,
    alumni: false,
    notes: null,
    discovered_at: NOW,
    edited_at: null,
    replied_at: null,
    check_in_on: null,
    check_in_note: null,
    created_at: NOW,
    updated_at: NOW,
    rank: 2,
    rank_reason: "recruiter",
    ...overrides,
  };
}

export function makeCompany(overrides: Partial<Company> = {}): Company {
  return {
    id: uuid(),
    name: "Acme",
    domain: "acme.example",
    ats_provider: "greenhouse",
    ats_slug: "acme",
    careers_url: "https://acme.example/careers",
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
    previous_applications: [],
    ...overrides,
  };
}

export function makeMasterResume(overrides: Partial<MasterResume> = {}): MasterResume {
  return {
    contact: {
      name: "Jordan",
      email: "jordan.rivera@example.com",
      phone: null,
      location: null,
      links: [],
    },
    education: [],
    education_first: true,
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
    tailored: null,
    original: false,
    created_at: NOW,
    updated_at: NOW,
    ...overrides,
  };
}

/**
 * Against makeMasterResume(): the latency bullet rewritten, the on-call rewrite rejected, and
 * nothing cut.
 */
export function makeTailoredSnapshot(overrides: Partial<TailoredSnapshot> = {}): TailoredSnapshot {
  const bullets = [
    {
      entry_id: "exp-acme",
      fact_id: "acme-latency",
      text: "Cut p99 API latency by 40% with Redis caching",
      fact_text: "Cut p99 latency by 40%",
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
  ];
  return {
    resume: {
      job_id: null,
      entries: [
        { entry_id: "exp-acme", bullets: bullets.map(({ fact_id, text }) => ({ fact_id, text })) },
      ],
      skills: {},
      relevance: {},
    },
    bullets,
    dropped_fact_ids: [],
    dropped_entry_ids: [],
    dropped_sections: [],
    ...overrides,
  };
}

export function makePreferences(overrides: Partial<Preferences> = {}): Preferences {
  return {
    titles: ["Backend Engineer", "Platform Engineer"],
    keywords: ["Python", "distributed systems"],
    excluded_keywords: { title: ["senior", "staff"], anywhere: ["security clearance"] },
    locations: ["New York, NY"],
    remote_ok: true,
    part_time_ok: false,
    min_fit_score: 0.6,
    daily_caps: { applications_per_day: 10, outreach_per_day: 5 },
    outreach: {
      work_start_hour: 9,
      work_end_hour: 17,
      follow_up_after_business_days: 5,
      connection_note_chars: 200,
      auto_suggest: true,
    },
    discovery: {
      companies: [],
      poll_boards: true,
      alert_emails: true,
      feeds: [],
      company_lists: [],
    },
    timezone: "America/New_York",
    resume_mode: "tailored",
    fill_essay_drafts: false,
    tick_terms_boxes: false,
    ...overrides,
  };
}

export function makeAppSettings(overrides: Partial<AppSettings> = {}): AppSettings {
  return {
    env: "dev",
    demo: false,
    apply_dry_run: true,
    apply_min_confidence: 0.75,
    digest_hour: 8,
    daily_caps: { applications_per_day: 10, outreach_per_day: 5 },
    gmail_alert_label: "teky-alerts",
    alert_emails: true,
    gmail_ats_senders_only: false,
    gmail_lookback_days: 14,
    ingest_interval_minutes: 30,
    llm_model_smart: "claude-sonnet-5-5",
    llm_model_fast: "claude-haiku-5-5",
    llm_configured: true,
    outreach: {
      work_start_hour: 9,
      work_end_hour: 17,
      follow_up_after_business_days: 5,
      connection_note_chars: 200,
      auto_suggest: true,
    },
    timezone: "America/New_York",
    brave_configured: false,
    github_configured: true,
    hunter_configured: false,
    gmail_send_blocker: null,
    handoff_available: true,
    outreach_enabled: true,
    gmail: {
      connected: true,
      connected_at: "2026-10-18T09:00:00Z",
      expires_at: "2026-10-25T09:00:00Z",
      expired: false,
      expires_soon: false,
      connect_url: "http://localhost:8000/api/gmail/connect",
    },
    ...overrides,
  };
}

export function makeFormField(overrides: Partial<FormField> = {}): FormField {
  return {
    key: "#first_name",
    label: "First Name",
    kind: "text",
    required: true,
    options: [],
    current_value: null,
    section: null,
    help_text: null,
    max_length: null,
    menu_before: [],
    rememberable: false,
    remember_by_default: false,
    savable_to_records: false,
    ...overrides,
  };
}

export function makeFormAnswer(overrides: Partial<FormAnswer> = {}): FormAnswer {
  return {
    field_key: "#first_name",
    value: "Jordan",
    source: "profile",
    confidence: 0.98,
    rationale: "",
    aliases: [],
    exact_name: false,
    only_among: [],
    sole_row: false,
    reused: null,
    to_records: false,
    ...overrides,
  };
}

/**
 * A Greenhouse form with a sure answer, a low-confidence essay, an unanswered required select and
 * the resume upload.
 */
export function makePreparedForm(overrides: Partial<PreparedForm> = {}): PreparedForm {
  return {
    application_id: uuid(),
    adapter: "greenhouse",
    form_url: "https://boards.greenhouse.io/acme/jobs/42",
    prepared_at: NOW,
    edited_at: null,
    fields: [
      makeFormField(),
      makeFormField({ key: "#resume", label: "Resume/CV", kind: "file" }),
      makeFormField({
        key: "#sponsorship",
        label: "Will you require visa sponsorship?",
        kind: "select",
        options: ["Yes", "No"],
      }),
      makeFormField({
        key: "#why",
        label: "Why Acme?",
        kind: "textarea",
        required: false,
      }),
    ],
    answers: [
      makeFormAnswer(),
      makeFormAnswer({
        field_key: "#resume",
        value: { kind: "resume", path: "/var/teky/resume.pdf", text: null },
        source: "resume",
        confidence: 1,
      }),
      makeFormAnswer({
        field_key: "#why",
        value: "I like rockets.",
        source: "llm",
        confidence: 0.6,
        rationale: "Drafted from the job description",
      }),
    ],
    unanswered: [{ field_key: "#sponsorship", reason: "profile.yaml doesn't say" }],
    blockers: [
      {
        reason: "required_unanswered",
        detail: "Will you require visa sponsorship?: profile.yaml doesn't say",
        field_key: "#sponsorship",
      },
    ],
    fill_report: [],
    missing_required: ["#sponsorship"],
    has_screenshot: true,
    has_final_screenshot: false,
    confirmation_text: null,
    ...overrides,
  };
}

const EMPTY_BUCKETS = ["≤ 3 days", "4-7 days", "1-2 weeks", "2-4 weeks", "4+ weeks"].map(
  (label) => ({ label, applications: 0, outreach: 0 }),
);

/** An empty range unless overridden; see makeBusyAnalytics for one with history in it. */
export function makeAnalytics(overrides: Partial<Analytics> = {}): Analytics {
  return {
    start: "2026-07-23",
    end: "2026-10-20",
    kpis: {
      jobs_discovered: 0,
      applications: 0,
      submitted: 0,
      responses: 0,
      interviews: 0,
      offers: 0,
      response_rate: null,
      outreach_sent: 0,
      outreach_replied: 0,
      outreach_reply_rate: null,
    },
    funnel: ["discovered", "matched", "tailored", "approved", "submitted", "response"].map(
      (stage) => ({ stage, count: 0 }),
    ),
    by_platform: [],
    by_resume: [],
    by_outreach_kind: [],
    applications: [],
    time_to_response: {
      application_median_days: null,
      outreach_median_days: null,
      buckets: EMPTY_BUCKETS,
    },
    weekly: [
      {
        week_start: "2026-10-05",
        discovered: 0,
        submitted: 0,
        responses: 0,
        outreach_sent: 0,
        replies: 0,
      },
      {
        week_start: "2026-10-12",
        discovered: 0,
        submitted: 0,
        responses: 0,
        outreach_sent: 0,
        replies: 0,
      },
    ],
    ...overrides,
  };
}

export function makeApplicationDetail(
  overrides: Partial<ApplicationDetail> = {},
): ApplicationDetail {
  const responded = overrides.outcome !== undefined && overrides.outcome !== "none";
  return {
    id: "app-detail",
    title: "Software Engineer",
    company: "Acme",
    platform: "linkedin",
    resume: "tailored",
    stages: ["matched", "tailored", "approved", "submitted", ...(responded ? ["response"] : [])],
    submitted_at: "2026-10-10T15:00:00Z",
    outcome: "none",
    outcome_at: null,
    interviews: [],
    ...overrides,
  };
}

export function makeBusyAnalytics(): Analytics {
  const counts = {
    discovered: 40,
    matched: 22,
    tailored: 18,
    approved: 12,
    submitted: 10,
    response: 4,
  };
  return makeAnalytics({
    kpis: {
      jobs_discovered: 40,
      applications: 22,
      submitted: 10,
      responses: 4,
      interviews: 2,
      offers: 1,
      response_rate: 0.4,
      outreach_sent: 8,
      outreach_replied: 3,
      outreach_reply_rate: 0.375,
    },
    funnel: Object.entries(counts).map(([stage, count]) => ({ stage, count })),
    by_platform: [
      { key: "linkedin", total: 6, responded: 3, rate: 0.5 },
      { key: "greenhouse", total: 4, responded: 1, rate: 0.25 },
    ],
    by_resume: [
      { key: "tailored", total: 9, responded: 4, rate: 0.4444 },
      { key: "master", total: 1, responded: 0, rate: 0 },
    ],
    by_outreach_kind: [{ key: "recruiter_email", total: 8, responded: 3, rate: 0.375 }],
    applications: [
      makeApplicationDetail({
        id: "a1",
        title: "Entry Level Software Developer",
        company: "IBM",
        outcome: "interview",
        outcome_at: "2026-10-14T17:42:00Z",
        interviews: [
          {
            kind: "online_assessment",
            at: "2026-10-14T17:42:00Z",
            subject: "Action Required: IBM Coding Assessment",
            gmail_id: "19a2b3c4d5",
          },
        ],
      }),
      makeApplicationDetail({
        id: "a2",
        title: "Platform Engineer",
        company: "Lumen Freight",
        platform: "greenhouse",
        outcome: "interview",
        interviews: [{ kind: "unspecified", at: "2026-10-15T12:00:00Z" }],
      }),
      makeApplicationDetail({ id: "a3", title: "Backend Engineer", company: "Acme" }),
    ],
    time_to_response: {
      application_median_days: 9.5,
      outreach_median_days: 2,
      buckets: EMPTY_BUCKETS.map((b, i) => ({
        ...b,
        applications: i % 2,
        outreach: i === 0 ? 3 : 0,
      })),
    },
    weekly: [
      {
        week_start: "2026-10-05",
        discovered: 25,
        submitted: 6,
        responses: 1,
        outreach_sent: 5,
        replies: 1,
      },
      {
        week_start: "2026-10-12",
        discovered: 15,
        submitted: 4,
        responses: 3,
        outreach_sent: 3,
        replies: 2,
      },
    ],
  });
}

export function makeProfile(overrides: Partial<Profile> = {}): Profile {
  return {
    legal_name: { first: "Morgan", middle: null, last: "Ellis" },
    preferred_name: null,
    email: "morgan.ellis@example.com",
    phone: "555-0100",
    address: {
      street: null,
      city: "Springfield",
      state: "IL",
      zip: null,
      country: "United States",
    },
    links: { linkedin: null, github: null, portfolio: null },
    work_authorization: {
      authorized_us: true,
      needs_sponsorship_now: false,
      needs_sponsorship_future: false,
      us_citizen: null,
      clearance: null,
    },
    earliest_start: null,
    willing_to_relocate: false,
    salary_expectation: null,
    education: null,
    school_other_names: {},
    work_history: [],
    languages: [],
    eeo: {
      gender: "decline",
      race: "decline",
      hispanic_latino: "decline",
      veteran: "decline",
      disability: "decline",
    },
    answer_bank: [],
    ask_each_time: [],
    ...overrides,
  };
}

export function makeSavedQuestion(overrides: Partial<SavedQuestion> = {}): SavedQuestion {
  return {
    id: "clearance",
    prompt: "Do you currently hold an active U.S. security clearance?",
    kind: "choice",
    options: ["Yes", "No"],
    suggested: null,
    hint: null,
    added: 1,
    status: "unanswered",
    answer: null,
    can_ask_each_time: true,
    ...overrides,
  };
}

/** The counts follow the questions given; every one answered by default. */
export function makeSavedQuestions(
  questions: SavedQuestion[] = [makeSavedQuestion({ status: "answered", answer: "No" })],
  latest = 1,
  remembered: SavedQuestions["remembered"] = [],
): SavedQuestions {
  return {
    questions,
    unanswered: questions.filter((q) => q.status === "unanswered").length,
    latest,
    remembered,
  };
}

export function makeProfileDraft(overrides: Partial<ProfileDraft> = {}): ProfileDraft {
  return {
    legal_name: { first: "Riley", middle: null, last: "Park" },
    preferred_name: null,
    email: "riley.park@example.com",
    phone: "555-0123",
    address: { street: null, city: "Riverton", state: "WY", zip: null, country: null },
    links: { linkedin: null, github: null, portfolio: null },
    education: {
      school: null,
      degree: null,
      major: null,
      gpa: null,
      start: null,
      graduation: null,
    },
    ...overrides,
  };
}

export function makeResumeImport(overrides: Partial<ResumeImport> = {}): ResumeImport {
  return {
    status: "none",
    uploaded_at: null,
    error: null,
    master: null,
    profile: null,
    warnings: [],
    confirmed: false,
    ...overrides,
  };
}
