"use client";

import {
  CalendarClockIcon,
  GraduationCapIcon,
  MessageSquarePlusIcon,
  SearchIcon,
  XIcon,
} from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { toast } from "sonner";

import { OutreachStatusBadge, kindLabels } from "@/components/outreach/badges";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { NativeSelect } from "@/components/ui/native-select";
import type { OutreachDraft, OutreachKind, RankedContact } from "@/lib/api/types";
import { formatDate } from "@/lib/format";
import {
  useCompanyContacts,
  useDiscoverContacts,
  useDraftOutreach,
  useSetAlumni,
  useSetCheckIn,
} from "@/lib/queries/contacts";
import { useOutreachDrafts } from "@/lib/queries/outreach-drafts";

import { AlumBadge, ContactKindBadge, EmailStatusBadge } from "./badges";

type Sort = "best" | "alumni" | "name";

const SORTS: Record<Sort, string> = {
  best: "Best match",
  alumni: "Alumni first",
  name: "Name",
};

function isAlum(contact: RankedContact) {
  return contact.alumni || contact.kind === "alumni";
}

/** The API's ranking is the "best" order, so the other sorts keep it as their tiebreak. */
export function arrangePeople(
  contacts: RankedContact[],
  sort: Sort,
  alumniOnly: boolean,
): RankedContact[] {
  const shown = alumniOnly ? contacts.filter(isAlum) : [...contacts];
  if (sort === "alumni") shown.sort((a, b) => Number(isAlum(b)) - Number(isAlum(a)));
  if (sort === "name") shown.sort((a, b) => a.full_name.localeCompare(b.full_name));
  return shown;
}

const DRAFTABLE: OutreachKind[] = [
  "recruiter_email",
  "hiring_manager_email",
  "alumni_email",
  "linkedin_connection_note",
  "linkedin_message",
];

/** People at the application's company, best first, with a way to write to each. */
export function PeopleSection({
  companyId,
  applicationId,
}: {
  companyId: string;
  applicationId: string;
}) {
  const contacts = useCompanyContacts(companyId, applicationId);
  const discover = useDiscoverContacts(companyId, applicationId);
  const drafts = useOutreachDrafts({ application_id: applicationId, limit: 200 });
  const [sort, setSort] = useState<Sort>("best");
  const [alumniOnly, setAlumniOnly] = useState(false);
  const shown = contacts.data ? arrangePeople(contacts.data, sort, alumniOnly) : [];
  const latest = new Map<string, OutreachDraft>();
  // Newest first from the API, so the first one per contact wins.
  for (const draft of drafts.data?.items ?? []) {
    if (!latest.has(draft.contact_id)) latest.set(draft.contact_id, draft);
  }

  return (
    <div className="space-y-3" aria-busy={discover.searching}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-muted-foreground text-sm">
          {discover.searching
            ? "Looking on the company’s site, GitHub and the web…"
            : "Found on the company’s own site, GitHub and web search. LinkedIn is never visited."}
        </p>
        <Button
          variant="outline"
          size="sm"
          onClick={discover.start}
          disabled={discover.searching || !discover.ready}
        >
          <SearchIcon aria-hidden />
          {discover.searching ? "Finding people…" : "Find people"}
        </Button>
      </div>
      {contacts.isPending ? (
        <Skeleton className="h-24 w-full" />
      ) : contacts.isError ? (
        <p className="text-muted-foreground text-sm">Couldn’t load people at this company.</p>
      ) : contacts.data.length === 0 ? (
        <p className="text-muted-foreground text-sm">No one found yet.</p>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm">
            <span className="flex items-center gap-2">
              <Label htmlFor={`people-sort-${companyId}`}>Sort</Label>
              <NativeSelect
                id={`people-sort-${companyId}`}
                value={sort}
                onChange={(event) => setSort(event.target.value as Sort)}
                className="w-36"
              >
                {Object.entries(SORTS).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </NativeSelect>
            </span>
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={alumniOnly}
                onChange={(event) => setAlumniOnly(event.target.checked)}
                className="accent-primary size-4"
              />
              Alumni only
            </label>
          </div>
          {shown.length === 0 ? (
            <p className="text-muted-foreground text-sm">
              No alumni found here yet. Web search finds them best.
            </p>
          ) : (
            <ul aria-label="People" className="divide-y rounded-lg border">
              {shown.map((contact) => (
                <ContactRow
                  key={contact.id}
                  contact={contact}
                  applicationId={applicationId}
                  draft={latest.get(contact.id)}
                />
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}

function ContactRow({
  contact,
  applicationId,
  draft,
}: {
  contact: RankedContact;
  applicationId: string;
  draft: OutreachDraft | undefined;
}) {
  return (
    <li aria-label={contact.full_name} className="flex flex-wrap items-start gap-3 px-3 py-2.5">
      <div className="min-w-0 flex-1 space-y-1 text-sm">
        <p className="flex flex-wrap items-center gap-2">
          <span className="font-medium">{contact.full_name}</span>
          <ContactKindBadge kind={contact.kind} />
          {contact.alumni && contact.kind !== "alumni" && <AlumBadge />}
          <span className="text-muted-foreground text-xs">{contact.rank_reason}</span>
        </p>
        {contact.title && <p className="text-muted-foreground">{contact.title}</p>}
        <p className="text-muted-foreground flex flex-wrap items-center gap-x-3 gap-y-1">
          {contact.email ? (
            <span className="inline-flex items-center gap-1.5">
              <a href={`mailto:${contact.email}`} className="hover:underline">
                {contact.email}
              </a>
              <EmailStatusBadge status={contact.email_status} />
            </span>
          ) : (
            <span>No email</span>
          )}
          {contact.linkedin_url && (
            // Only a link for the user to open; Teky never fetches LinkedIn itself.
            <a
              href={contact.linkedin_url}
              target="_blank"
              rel="noreferrer"
              className="hover:underline"
            >
              LinkedIn
              <span className="sr-only"> (opens in a new tab)</span>
            </a>
          )}
          {contact.source_url && (
            <a
              href={contact.source_url}
              target="_blank"
              rel="noreferrer"
              className="hover:underline"
            >
              Source
              <span className="sr-only"> (opens in a new tab)</span>
            </a>
          )}
        </p>
        {contact.check_in_on && (
          // Keyed by the day, so a moved date resets what's picked.
          <CheckIn key={contact.check_in_on} contact={contact} day={contact.check_in_on} />
        )}
        {draft && (
          <p className="flex items-center gap-2 text-xs">
            <OutreachStatusBadge status={draft.status} />
            <Link
              href={`/outreach?status=all&draft=${draft.id}`}
              className="underline underline-offset-3"
            >
              Open message
            </Link>
          </p>
        )}
      </div>
      <AlumToggle contact={contact} />
      <DraftButton contact={contact} applicationId={applicationId} />
    </li>
  );
}

/** The day they asked to hear back, when Teky drafts the check-in for review. */
function CheckIn({ contact, day }: { contact: RankedContact; day: string }) {
  const setCheckIn = useSetCheckIn();
  const [picked, setPicked] = useState(day);
  const inputId = `check-in-${contact.id}`;
  return (
    <div className="space-y-1">
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          setCheckIn.mutate({ contactId: contact.id, day: picked });
        }}
      >
        <CalendarClockIcon className="size-4 shrink-0" aria-hidden />
        {/* A bare date parses as UTC midnight, which is the day before west of Greenwich. */}
        <span>Check in on {formatDate(`${day}T12:00:00`)}</span>
        <Label htmlFor={inputId} className="sr-only">
          Check-in date for {contact.full_name}
        </Label>
        <Input
          id={inputId}
          type="date"
          required
          value={picked}
          onChange={(event) => setPicked(event.target.value)}
          className="h-7 w-36 text-xs"
        />
        {picked !== day && (
          <Button type="submit" variant="outline" size="sm" disabled={setCheckIn.isPending}>
            Move
          </Button>
        )}
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={`Don’t check in with ${contact.full_name}`}
          title="Don’t check in"
          disabled={setCheckIn.isPending}
          onClick={() => setCheckIn.mutate({ contactId: contact.id, day: null })}
        >
          <XIcon aria-hidden />
        </Button>
      </form>
      {contact.check_in_note && (
        <p className="text-muted-foreground text-xs">{contact.check_in_note}</p>
      )}
    </div>
  );
}

function AlumToggle({ contact }: { contact: RankedContact }) {
  const setAlumni = useSetAlumni();
  const label = contact.alumni
    ? `Unmark ${contact.full_name} as an alum`
    : `Mark ${contact.full_name} as an alum`;
  return (
    <Button
      variant="ghost"
      size="icon-sm"
      aria-label={label}
      aria-pressed={contact.alumni}
      title={label}
      disabled={setAlumni.isPending}
      onClick={() => setAlumni.mutate({ contactId: contact.id, alumni: !contact.alumni })}
      className={contact.alumni ? "text-primary" : "text-muted-foreground"}
    >
      <GraduationCapIcon aria-hidden />
    </Button>
  );
}

function isEmailable(contact: RankedContact) {
  return Boolean(contact.email) && contact.email_status !== "invalid";
}

/** Why a kind of message can't go to this contact, if it can't. */
function unavailable(contact: RankedContact, kind: OutreachKind): string | null {
  if (kind.endsWith("_email")) return isEmailable(contact) ? null : "no usable email";
  // The extension inserts LinkedIn drafts on the person's profile, so it needs one.
  return contact.linkedin_url ? null : "no LinkedIn profile";
}

function suggestedKind(contact: RankedContact): OutreachKind {
  if (!isEmailable(contact)) return "linkedin_connection_note";
  if (contact.kind === "recruiter") return "recruiter_email";
  if (contact.kind === "alumni") return "alumni_email";
  return "hiring_manager_email";
}

function DraftButton({
  contact,
  applicationId,
}: {
  contact: RankedContact;
  applicationId: string;
}) {
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<OutreachKind>(() => suggestedKind(contact));
  const draft = useDraftOutreach(applicationId);
  const router = useRouter();
  const selectId = `kind-${contact.id}`;

  return (
    <>
      <Button
        variant="outline"
        size="sm"
        onClick={() => {
          // Picked on open, so it follows what discovery has found since the page loaded.
          setKind(suggestedKind(contact));
          setOpen(true);
        }}
      >
        <MessageSquarePlusIcon aria-hidden />
        Draft message
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Draft a message to {contact.full_name}</DialogTitle>
            <DialogDescription>
              Teky writes it from your resume and puts it in review. Nothing is sent until you
              approve it.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor={selectId}>Kind of message</Label>
            <NativeSelect
              id={selectId}
              value={kind}
              onChange={(event) => setKind(event.target.value as OutreachKind)}
            >
              {DRAFTABLE.map((option) => {
                const why = unavailable(contact, option);
                return (
                  <option key={option} value={option} disabled={why !== null}>
                    {kindLabels[option]}
                    {why ? ` (${why})` : ""}
                  </option>
                );
              })}
            </NativeSelect>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setOpen(false)}>
              Cancel
            </Button>
            <Button
              disabled={draft.isPending || unavailable(contact, kind) !== null}
              onClick={() =>
                draft.mutate(
                  { contact_id: contact.id, kind },
                  {
                    onSuccess: (created) => {
                      setOpen(false);
                      toast.success("Draft ready for review", {
                        description: created.violations.length
                          ? "The check flagged a few things to fix first."
                          : undefined,
                        action: {
                          label: "Open",
                          onClick: () => router.push(`/outreach?draft=${created.id}`),
                        },
                      });
                    },
                  },
                )
              }
            >
              {draft.isPending ? "Drafting…" : "Draft"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
