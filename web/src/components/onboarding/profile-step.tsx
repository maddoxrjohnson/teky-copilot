"use client";

import { type FormEvent, useId, useState } from "react";

import { ErrorState } from "@/components/error-state";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/native-select";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import type { BankAnswer, Profile, ProfileDraft, ProfileInput } from "@/lib/api/types";
import { useProfile, useSaveProfile } from "@/lib/queries/onboarding";
import { useResumeImport } from "@/lib/queries/resume";

import { FieldError, FormError, StepActions, TextField, YesNo } from "./fields";
import { useLoadedOnce } from "./loaded-once";

/** The answer-bank question this step owns; other bank entries are left alone. */
export const HEARD_PATTERN = "How did you hear about this job?";

type Eeo = ProfileInput["eeo"];

const EEO_FIELDS: {
  key: keyof Eeo;
  label: string;
  options: [string, string][];
}[] = [
  {
    key: "gender",
    label: "Gender",
    options: [
      ["male", "Male"],
      ["female", "Female"],
      ["non_binary", "Non-binary"],
    ],
  },
  {
    key: "race",
    label: "Race",
    options: [
      ["american_indian", "American Indian or Alaska Native"],
      ["asian", "Asian"],
      ["black", "Black or African American"],
      ["hispanic", "Hispanic or Latino"],
      ["pacific_islander", "Native Hawaiian or Pacific Islander"],
      ["white", "White"],
      ["two_or_more", "Two or more races"],
    ],
  },
  {
    key: "hispanic_latino",
    label: "Hispanic or Latino",
    options: [
      ["yes", "Yes"],
      ["no", "No"],
    ],
  },
  {
    key: "veteran",
    label: "Veteran status",
    options: [
      ["not_veteran", "I am not a protected veteran"],
      ["protected_veteran", "I am a protected veteran"],
    ],
  },
  {
    key: "disability",
    label: "Disability",
    options: [
      ["yes", "Yes, I have a disability"],
      ["no", "No, I don’t have a disability"],
    ],
  },
];

const DECLINED: Eeo = {
  gender: "decline",
  race: "decline",
  hispanic_latino: "decline",
  veteran: "decline",
  disability: "decline",
};

type Values = {
  first: string;
  middle: string;
  last: string;
  preferred: string;
  email: string;
  phone: string;
  street: string;
  city: string;
  state: string;
  zip: string;
  country: string;
  linkedin: string;
  github: string;
  portfolio: string;
  authorized: boolean | null;
  sponsorNow: boolean | null;
  sponsorLater: boolean | null;
  eeo: Eeo;
  salaryMin: string;
  salaryMax: string;
  earliestStart: string;
  relocate: boolean | null;
  heard: string;
};

type Errors = Partial<Record<keyof Values, string>>;

/** The answers page's id for this question, so it fills forms after the job's real source. */
export const HEARD_QUESTION = "how_found";

function heardEntry(bank: BankAnswer[]) {
  const tagged = bank.findIndex((entry) => entry.question === HEARD_QUESTION);
  if (tagged >= 0) return tagged;
  return bank.findIndex((entry) =>
    entry.patterns.some((pattern) => pattern.toLowerCase().includes("how did you hear")),
  );
}

function fromProfile(profile: Profile): Values {
  const heard = heardEntry(profile.answer_bank);
  return {
    first: profile.legal_name.first,
    middle: profile.legal_name.middle ?? "",
    last: profile.legal_name.last,
    preferred: profile.preferred_name ?? "",
    email: profile.email,
    phone: profile.phone,
    street: profile.address.street ?? "",
    city: profile.address.city,
    state: profile.address.state,
    zip: profile.address.zip ?? "",
    country: profile.address.country,
    linkedin: profile.links.linkedin ?? "",
    github: profile.links.github ?? "",
    portfolio: profile.links.portfolio ?? "",
    authorized: profile.work_authorization.authorized_us,
    sponsorNow: profile.work_authorization.needs_sponsorship_now,
    sponsorLater: profile.work_authorization.needs_sponsorship_future,
    eeo: { ...profile.eeo },
    salaryMin: profile.salary_expectation ? String(profile.salary_expectation.min) : "",
    salaryMax: profile.salary_expectation ? String(profile.salary_expectation.max) : "",
    earliestStart: profile.earliest_start ?? "",
    relocate: profile.willing_to_relocate,
    heard: heard >= 0 ? profile.answer_bank[heard].answer : "",
  };
}

function fromDraft(draft: ProfileDraft | null): Values {
  return {
    first: draft?.legal_name.first ?? "",
    middle: draft?.legal_name.middle ?? "",
    last: draft?.legal_name.last ?? "",
    preferred: draft?.preferred_name ?? "",
    email: draft?.email ?? "",
    phone: draft?.phone ?? "",
    street: draft?.address.street ?? "",
    city: draft?.address.city ?? "",
    state: draft?.address.state ?? "",
    zip: draft?.address.zip ?? "",
    country: draft?.address.country ?? "",
    linkedin: draft?.links.linkedin ?? "",
    github: draft?.links.github ?? "",
    portfolio: draft?.links.portfolio ?? "",
    authorized: null,
    sponsorNow: null,
    sponsorLater: null,
    eeo: DECLINED,
    salaryMin: "",
    salaryMax: "",
    earliestStart: "",
    relocate: null,
    heard: "",
  };
}

function orNull(text: string) {
  const trimmed = text.trim();
  return trimmed ? trimmed : null;
}

function wholeNumber(text: string): number | null {
  return /^\d+$/.test(text.trim()) ? Number(text) : null;
}

function check(values: Values): Errors {
  const errors: Errors = {};
  const required = ["first", "last", "email", "phone", "city", "state"] as const;
  for (const key of required) {
    if (!values[key].trim()) errors[key] = "Fill this in.";
  }
  if (values.email.trim() && !values.email.includes("@"))
    errors.email = "Check this email address.";
  for (const key of ["authorized", "sponsorNow", "sponsorLater", "relocate"] as const) {
    if (values[key] === null) errors[key] = "Choose yes or no.";
  }
  const min = values.salaryMin.trim();
  const max = values.salaryMax.trim();
  if (min || max) {
    if (wholeNumber(min) === null) errors.salaryMin = "Use a whole number, like 85000.";
    if (wholeNumber(max) === null) errors.salaryMax = "Use a whole number, like 95000.";
    const low = wholeNumber(min);
    const high = wholeNumber(max);
    if (low !== null && high !== null && low > high) {
      errors.salaryMax = "The highest salary can’t be lower than the lowest.";
    }
  }
  return errors;
}

function updatedBank(bank: BankAnswer[], heard: string): BankAnswer[] {
  const index = heardEntry(bank);
  const answer = heard.trim();
  if (index < 0) {
    return answer
      ? [
          ...bank,
          {
            patterns: [HEARD_PATTERN],
            answer,
            kind: "text",
            question: HEARD_QUESTION,
            strict: false,
          },
        ]
      : bank;
  }
  if (!answer) return bank.filter((_, i) => i !== index);
  // Only the answer changes, so patterns added by hand keep matching.
  return bank.map((entry, i) =>
    i === index ? { ...entry, answer, question: HEARD_QUESTION } : entry,
  );
}

/**
 * The whole profile to save. What the form doesn't show comes from the saved profile, so a hand
 * edited work history, languages or clearance survive. Education is never taken from the draft:
 * left out, it comes from the reviewed resume. Given what the form first showed, answers the
 * answers page also saves are taken from the form only where he changed them here.
 */
export function buildProfile(
  values: Values,
  existing: Profile | null,
  shown: Values | null = null,
): ProfileInput {
  const min = wholeNumber(values.salaryMin);
  const max = wholeNumber(values.salaryMax);
  const kept = (...keys: (keyof Values)[]) =>
    existing !== null && shown !== null && keys.every((key) => values[key] === shown[key]);

  return {
    school_other_names: {},
    work_history: [],
    languages: [],
    ask_each_time: [],
    ...existing,
    legal_name: {
      first: values.first.trim(),
      middle: orNull(values.middle),
      last: values.last.trim(),
    },
    preferred_name: orNull(values.preferred),
    email: values.email.trim(),
    phone: values.phone.trim(),
    address: {
      street: orNull(values.street),
      city: values.city.trim(),
      state: values.state.trim(),
      zip: orNull(values.zip),
      country: values.country.trim() || "United States",
    },
    links: {
      linkedin: orNull(values.linkedin),
      github: orNull(values.github),
      portfolio: orNull(values.portfolio),
    },
    work_authorization: {
      us_citizen: null,
      clearance: null,
      ...existing?.work_authorization,
      authorized_us: values.authorized === true,
      needs_sponsorship_now: values.sponsorNow === true,
      needs_sponsorship_future: values.sponsorLater === true,
    },
    earliest_start: kept("earliestStart") ? existing!.earliest_start : orNull(values.earliestStart),
    willing_to_relocate: kept("relocate")
      ? existing!.willing_to_relocate
      : values.relocate === true,
    salary_expectation: kept("salaryMin", "salaryMax")
      ? existing!.salary_expectation
      : min !== null && max !== null
        ? { min, max, currency: existing?.salary_expectation?.currency ?? "USD" }
        : null,
    eeo: values.eeo,
    answer_bank: kept("heard")
      ? existing!.answer_bank
      : updatedBank(existing?.answer_bank ?? [], values.heard),
  };
}

export function ProfileStep({ onNext, onBack }: { onNext: () => void; onBack: () => void }) {
  const profile = useProfile();
  const imported = useResumeImport();
  const code = profile.error instanceof ApiError ? profile.error.code : null;
  const failed =
    !profile.data && profile.isError && code !== "profile_missing" && code !== "profile_invalid";
  const start = useLoadedOnce(!profile.isPending && !imported.isPending && !failed, () => ({
    existing: profile.data ?? null,
    draft: imported.data?.status === "ready" ? imported.data.profile : null,
    unreadable: !profile.data && code === "profile_invalid",
  }));

  if (start) {
    return (
      <ProfileForm
        existing={start.existing}
        draft={start.draft}
        unreadable={start.unreadable}
        onNext={onNext}
        onBack={onBack}
      />
    );
  }
  if (failed) {
    return (
      <ErrorState
        title="Couldn’t load your answers."
        error={profile.error}
        onRetry={profile.refetch}
      />
    );
  }
  return <Skeleton className="h-96 w-full" />;
}

function ProfileForm({
  existing,
  draft,
  unreadable,
  onNext,
  onBack,
}: {
  existing: Profile | null;
  draft: ProfileDraft | null;
  unreadable: boolean;
  onNext: () => void;
  onBack: () => void;
}) {
  const [shown] = useState<Values>(() => (existing ? fromProfile(existing) : fromDraft(draft)));
  const [values, setValues] = useState<Values>(shown);
  const [errors, setErrors] = useState<Errors>({});
  const save = useSaveProfile();
  // Answers saved meanwhile in another tab come back in a refetch, so saving keeps them.
  const latest = useProfile();
  const ids = useId();

  function field(key: keyof Values) {
    return {
      value: values[key] as string,
      onChange: (value: string) => setValues((current) => ({ ...current, [key]: value })),
      error: errors[key],
    };
  }

  function yesNo(key: "authorized" | "sponsorNow" | "sponsorLater" | "relocate") {
    return {
      value: values[key],
      onChange: (value: boolean) => setValues((current) => ({ ...current, [key]: value })),
      error: errors[key],
    };
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const found = check(values);
    setErrors(found);
    if (Object.keys(found).length > 0) return;
    save.mutate(buildProfile(values, latest.data ?? existing, shown), { onSuccess: onNext });
  }

  return (
    <form onSubmit={submit} noValidate className="space-y-6">
      <p className="text-muted-foreground text-sm">
        Job applications ask the same questions every time. Answer them once here and Teky fills
        them in for you.
      </p>
      {unreadable ? (
        <p role="note" className="bg-muted/50 rounded-lg border px-3 py-2 text-sm">
          Teky couldn’t read your saved details, so this form starts fresh. Saving replaces your
          saved details with what you enter here.
        </p>
      ) : null}

      <fieldset className="space-y-3">
        <legend className="mb-2 font-medium">Your name</legend>
        <div className="grid gap-3 sm:grid-cols-3">
          <TextField
            label="Legal first name"
            required
            autoComplete="given-name"
            {...field("first")}
          />
          <TextField label="Middle name" autoComplete="additional-name" {...field("middle")} />
          <TextField
            label="Legal last name"
            required
            autoComplete="family-name"
            {...field("last")}
          />
        </div>
        <TextField
          label="Preferred name"
          hint="Only if you go by a different first name."
          autoComplete="nickname"
          {...field("preferred")}
        />
      </fieldset>

      <fieldset className="space-y-3">
        <legend className="mb-2 font-medium">Contact</legend>
        <div className="grid gap-3 sm:grid-cols-2">
          <TextField label="Email" type="email" required autoComplete="email" {...field("email")} />
          <TextField label="Phone" type="tel" required autoComplete="tel" {...field("phone")} />
        </div>
      </fieldset>

      <fieldset className="space-y-3">
        <legend className="mb-2 font-medium">Address</legend>
        <TextField label="Street" autoComplete="street-address" {...field("street")} />
        <div className="grid gap-3 sm:grid-cols-2">
          <TextField label="City" required autoComplete="address-level2" {...field("city")} />
          <TextField label="State" required autoComplete="address-level1" {...field("state")} />
          <TextField label="ZIP code" autoComplete="postal-code" {...field("zip")} />
          <TextField
            label="Country"
            hint="Leave blank for United States."
            autoComplete="country-name"
            {...field("country")}
          />
        </div>
      </fieldset>

      <fieldset className="space-y-3">
        <legend className="mb-2 font-medium">Links</legend>
        <div className="grid gap-3 sm:grid-cols-3">
          <TextField label="LinkedIn" type="url" {...field("linkedin")} />
          <TextField label="GitHub" type="url" {...field("github")} />
          <TextField label="Website" type="url" {...field("portfolio")} />
        </div>
      </fieldset>

      <fieldset className="space-y-3">
        <legend className="mb-2 font-medium">Work authorization</legend>
        <YesNo legend="Are you allowed to work in the US?" {...yesNo("authorized")} />
        <YesNo
          legend="Do you need visa sponsorship to work in the US now?"
          {...yesNo("sponsorNow")}
        />
        <YesNo legend="Will you need visa sponsorship in the future?" {...yesNo("sponsorLater")} />
      </fieldset>

      <fieldset className="space-y-3">
        <legend className="mb-2 font-medium">Equal opportunity questions</legend>
        <p id={`${ids}-eeo-hint`} className="text-muted-foreground text-xs">
          Employers ask these for government reports. You can always decline to answer.
        </p>
        <div className="grid gap-3 sm:grid-cols-2">
          {EEO_FIELDS.map(({ key, label, options }) => (
            <div key={key} className="space-y-1.5">
              <Label htmlFor={`${ids}-${key}`}>{label}</Label>
              <NativeSelect
                id={`${ids}-${key}`}
                value={values.eeo[key]}
                aria-describedby={`${ids}-eeo-hint`}
                onChange={(event) =>
                  setValues((current) => ({
                    ...current,
                    eeo: { ...current.eeo, [key]: event.target.value },
                  }))
                }
              >
                <option value="decline">Decline to answer</option>
                {options.map(([value, text]) => (
                  <option key={value} value={value}>
                    {text}
                  </option>
                ))}
              </NativeSelect>
            </div>
          ))}
        </div>
      </fieldset>

      <fieldset className="space-y-3">
        <legend className="mb-2 font-medium">Pay and start date</legend>
        <p className="text-muted-foreground text-xs">
          Optional. Give both salary numbers or neither, in US dollars a year.
        </p>
        <div className="grid gap-3 sm:grid-cols-3">
          <TextField
            label="Lowest salary"
            type="number"
            inputMode="numeric"
            {...field("salaryMin")}
          />
          <TextField
            label="Highest salary"
            type="number"
            inputMode="numeric"
            {...field("salaryMax")}
          />
          <TextField label="Earliest start date" type="date" {...field("earliestStart")} />
        </div>
        <YesNo legend="Are you willing to relocate?" {...yesNo("relocate")} />
      </fieldset>

      <TextField
        label="When a form asks how you heard about the job"
        hint="Optional. Leave it blank and Teky names the site where it found the job."
        {...field("heard")}
      />

      <p className="text-muted-foreground text-sm">
        Forms ask more, like notice period or security clearance.{" "}
        <a
          href="/settings/answers"
          target="_blank"
          rel="noreferrer"
          className="text-foreground font-medium underline underline-offset-3"
        >
          Answer those once in Your answers
        </a>{" "}
        (opens in a new tab) after saving this step, or any time from Settings.
      </p>

      {Object.keys(errors).length > 0 ? (
        <FieldError id={`${ids}-errors`}>
          Some answers are missing. Check the marked boxes.
        </FieldError>
      ) : null}
      <FormError error={save.error} />
      <StepActions onBack={onBack} pending={save.isPending} />
    </form>
  );
}
