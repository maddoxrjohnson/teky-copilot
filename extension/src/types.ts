// Mirrors backend/src/teky/apply (form.py, answers.py) and the /api/copilot responses.

export type FieldKind =
  | "text"
  | "textarea"
  | "email"
  | "tel"
  | "url"
  | "select"
  | "radio"
  | "checkbox"
  | "file"
  | "date"
  | "combobox";

export type FieldValue = string | string[] | null;

export interface FormField {
  key: string;
  label: string;
  kind: FieldKind;
  required: boolean;
  options: string[];
  option_keys: string[];
  current_value: FieldValue;
  section: string | null;
  help_text: string | null;
}

export type Source = "profile" | "resume" | "answer_bank" | "llm" | "default" | "human";

export interface FileRef {
  kind: "resume" | "cover_letter";
  path: string;
}

export interface Answer {
  field_key: string;
  value: string | string[] | FileRef;
  source: Source;
  confidence: number;
  rationale: string;
}

export interface Unanswered {
  field_key: string;
  reason: string;
}

export interface AnswerSheet {
  answers: Answer[];
  unanswered: Unanswered[];
}

export interface CopilotAnswers extends AnswerSheet {
  /** Teky saved its answers to the dashboard for approval and none are to be filled yet. */
  needs_review: boolean;
  review_url: string | null;
}

export interface CopilotMe {
  ok: boolean;
  pairing_id: string;
  // connect_url is null in the demo, which never connects Gmail.
  gmail: {
    connected: boolean;
    expired: boolean;
    expires_soon: boolean;
    connect_url: string | null;
  };
  // Null when Teky can't tell which version it hands out.
  latest_version: string | null;
  download_url: string;
}

export interface QueuedApplication {
  application_id: string;
  job: {
    title: string;
    company: string;
    location: string | null;
    url: string | null;
    platform: string | null;
  };
  resume_pdf_url: string | null;
  approved_at: string | null;
}

export interface Match {
  application_id: string;
  confidence: number;
}

export interface JobMatch {
  job_id: string;
  title: string;
  company: string;
  fit_score: number | null;
  confidence: number;
}

export interface ApplyButton {
  kind: "easy_apply" | "external";
  url: string | null;
}

export interface SentListing {
  url: string;
  title: string | null;
  company: string | null;
  location: string | null;
  text: string | null;
  apply: ApplyButton | null;
  job_id: string | null;
  confirmed: boolean;
}

export interface JobSent {
  outcome: "sent" | "linked" | "confirm";
  job_id: string;
  title: string;
  company: string;
  fit_score: number | null;
  confidence: number;
  created: boolean;
  description_saved: boolean;
  has_description: boolean;
  ats_linked: boolean;
  application_id: string | null;
  application_status: string | null;
  rescore_queued: boolean;
}

export interface DescriptionSaved {
  job_id: string;
  chars: number;
  rescore_queued: boolean;
}

export interface OutreachDraft {
  draft_id: string;
  contact: {
    name: string;
    title: string | null;
    company: string | null;
    profile_url: string | null;
  };
  body: string;
  note_fits: boolean;
}

export interface PageContext {
  url: string;
  title: string | null;
  company: string | null;
}

export interface Resume {
  name: string;
  base64: string;
}

export interface FillSummary {
  filled: number;
  flagged: number;
  page_url: string;
}

// LinkedIn's limit for a connection note on a paid account; free accounts get 200, which the
// box's own maxlength enforces.
export const NOTE_LIMIT = 300;

export type NoteResult =
  | { ok: true; target: "note" | "message" }
  | { ok: false; error: string }
  | { ok: false; confirm: true; heading: string | null };
