import { Badge } from "@/components/ui/badge";
import type { ContactKind, EmailStatus } from "@/lib/api/types";

const kindLabels: Record<ContactKind, string> = {
  recruiter: "Recruiter",
  hiring_manager: "Hiring manager",
  engineer: "Engineer",
  alumni: "Alum",
  other: "Other",
};

export function ContactKindBadge({ kind }: { kind: ContactKind }) {
  return <Badge variant={kind === "other" ? "outline" : "secondary"}>{kindLabels[kind]}</Badge>;
}

// For an alum whose role badge says something else, like a recruiter.
export function AlumBadge() {
  return <Badge variant="secondary">Alum</Badge>;
}

const emailLabels: Record<EmailStatus, { label: string; hint: string }> = {
  verified: { label: "Verified", hint: "Confirmed by Hunter or by you" },
  likely: { label: "Likely", hint: "Published, or follows the company’s known pattern" },
  unverified: { label: "Unverified", hint: "A guess from the name and domain" },
  invalid: { label: "Invalid", hint: "Bounced, or the domain takes no mail" },
};

export function EmailStatusBadge({ status }: { status: EmailStatus }) {
  const { label, hint } = emailLabels[status];
  const tone =
    status === "verified"
      ? "border-emerald-500/40 text-emerald-700 dark:text-emerald-400"
      : status === "likely"
        ? "border-sky-500/40 text-sky-700 dark:text-sky-400"
        : status === "invalid"
          ? ""
          : "text-muted-foreground";
  return (
    <Badge variant={status === "invalid" ? "destructive" : "outline"} className={tone} title={hint}>
      {label}
    </Badge>
  );
}
