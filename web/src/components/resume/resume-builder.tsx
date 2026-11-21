"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useState, useSyncExternalStore, type ReactNode } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import {
  emptyRole,
  forgetAdded,
  getProgress,
  getServerProgress,
  openProgress,
  setCurrentRole,
  subscribeProgress,
  updateRole,
  type RoleProgress,
} from "@/components/resume/build-progress";
import { RoleBuilder, type SaveError } from "@/components/resume/role-builder";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import type { MasterResume, RoleBulletsOut } from "@/lib/api/types";
import { addBullets } from "@/lib/master-resume";
import { useSaveMasterResume } from "@/lib/queries/onboarding";
import {
  masterResumeQuery,
  useMasterResume,
  useRoleBullets,
  useRoleQuestions,
} from "@/lib/queries/resume";
import { useAppSettings } from "@/lib/queries/settings";

type Role = MasterResume["experience"][number];

/** roleInUrl false keeps the current job out of the address and drops the links back to the
 * resume, for use inside another page such as the setup wizard. */
export function ResumeBuilder({
  roleInUrl = true,
  onAdded,
}: {
  roleInUrl?: boolean;
  onAdded?: () => void;
} = {}) {
  const master = useMasterResume();
  const settings = useAppSettings();
  const linkedRole = useSearchParams().get("role");
  const roleParam = roleInUrl ? linkedRole : null;

  // Waits for the settings too, so the demo never flashes the building controls. A failed
  // background refetch keeps the data it had, so the error shows only when there's none.
  if (!master.data) {
    if (master.isError) {
      return (
        <ErrorState
          title="Couldn’t load your resume."
          error={master.error}
          onRetry={master.refetch}
        />
      );
    }
    return <BuilderSkeleton />;
  }
  if (!settings.data) {
    if (settings.isError) {
      return (
        <ErrorState
          title="Couldn’t load Teky’s settings."
          error={settings.error}
          onRetry={settings.refetch}
        />
      );
    }
    return <BuilderSkeleton />;
  }
  if (settings.data.demo) {
    return (
      <Note>
        This is the demo, so adding to the resume is turned off here.
        {roleInUrl ? (
          <>
            {" "}
            <Link href="/resume" className="underline">
              Back to the resume
            </Link>
          </>
        ) : null}
      </Note>
    );
  }
  if (master.data.experience.length === 0) {
    return (
      <Note>
        There are no jobs on your resume yet, so there’s nothing to add detail to.
        {roleInUrl ? (
          <>
            {" "}
            <Link href="/resume" className="underline">
              Back to your resume
            </Link>
          </>
        ) : null}
      </Note>
    );
  }
  return (
    <Builder
      experience={master.data.experience}
      roleParam={roleParam}
      roleInUrl={roleInUrl}
      onAdded={onAdded}
    />
  );
}

function withQuestions(role: RoleProgress, asked: string[]): RoleProgress {
  const known = new Set(role.answers.map((item) => item.question));
  const fresh = asked.filter((question) => !known.has(question));
  return {
    ...role,
    answers: [...role.answers, ...fresh.map((question) => ({ question, answer: "" }))],
    nothingMore: fresh.length === 0,
  };
}

// Drafting again keeps what was already kept or dropped and adds only drafts not seen before.
function withDrafts(role: RoleProgress, { bullets, dropped }: RoleBulletsOut): RoleProgress {
  const decided = (role.proposals ?? []).filter((proposal) => proposal.decision !== "undecided");
  const seen = new Set(decided.map((proposal) => proposal.text));
  const fresh = bullets.filter((text) => !seen.has(text));
  return {
    ...role,
    proposals: [...decided, ...fresh.map((text) => ({ text, decision: "undecided" as const }))],
    dropped,
  };
}

function Builder({
  experience,
  roleParam,
  roleInUrl,
  onAdded,
}: {
  experience: Role[];
  roleParam: string | null;
  roleInUrl: boolean;
  onAdded?: () => void;
}) {
  const router = useRouter();
  const queryClient = useQueryClient();
  // Results are stored from the hooks' own onSuccess, so leaving mid-request loses nothing.
  const questions = useRoleQuestions({
    onSuccess: (data, { roleId }) =>
      updateRole(roleId, (role) => withQuestions(role, data.questions)),
  });
  const bullets = useRoleBullets({
    onSuccess: (data, { roleId }) => updateRole(roleId, (role) => withDrafts(role, data)),
  });
  const save = useSaveMasterResume({ onSaved: forgetAdded });
  const [preparing, setPreparing] = useState(false);
  const [saveError, setSaveError] = useState<SaveError | null>(null);
  useState(() => openProgress(experience, roleParam));
  const progress = useSyncExternalStore(subscribeProgress, getProgress, getServerProgress);

  const index = experience.findIndex((role) => role.id === progress.current);
  const live = index >= 0 ? experience[index] : undefined;
  // Keeps showing a job someone took off the resume meanwhile, so its drafts stay readable.
  const [lastRole, setLastRole] = useState(live ?? experience[0]);
  if (live && live !== lastRole) setLastRole(live);
  const role = live ?? (lastRole.id === progress.current ? lastRole : experience[0]);
  const previous = index > 0 ? experience[index - 1] : undefined;
  const next = experience[index + 1];
  const saving = preparing || save.isPending;
  const busy = questions.isPending || bullets.isPending || saving;

  function go(id: string) {
    setSaveError(null);
    setCurrentRole(id);
    if (roleInUrl) router.replace(`/resume/build?role=${encodeURIComponent(id)}`);
  }

  async function addToRole(texts: string[]) {
    const { id, role: title } = role;
    setSaveError(null);
    setPreparing(true);
    let latest: MasterResume;
    try {
      // Built from the server's copy, so a change made elsewhere since isn't overwritten.
      latest = await queryClient.fetchQuery({ ...masterResumeQuery, staleTime: 0 });
    } catch (error) {
      setSaveError({
        roleId: id,
        message: `Couldn’t check your resume first: ${(error as Error).message}`,
      });
      return;
    } finally {
      setPreparing(false);
    }
    const body = addBullets(latest, id, texts);
    if (!body) {
      setSaveError({
        roleId: id,
        message:
          "This job isn’t on your resume any more, so nothing was added. Go back to your resume to check it.",
      });
      return;
    }
    save.mutate(
      { body, reviewedUpload: null },
      {
        onSuccess: () => {
          toast.success(
            `Added ${texts.length} ${texts.length === 1 ? "bullet" : "bullets"} to ${title}`,
          );
          updateRole(id, () => null);
          onAdded?.();
          const after = body.experience[body.experience.findIndex((r) => r.id === id) + 1];
          if (after) go(after.id);
        },
        onError: (error) =>
          setSaveError({ roleId: id, message: `Couldn’t add them: ${error.message}` }),
      },
    );
  }

  return (
    <div className="max-w-3xl space-y-6">
      <nav aria-label="Jobs" className="flex flex-wrap items-center justify-between gap-3">
        <Button
          variant="outline"
          size="sm"
          disabled={!previous || busy}
          onClick={() => previous && go(previous.id)}
        >
          Previous job
        </Button>
        <p className="text-muted-foreground text-sm">
          {index >= 0
            ? `Job ${index + 1} of ${experience.length}`
            : "This job isn’t on your resume any more"}
        </p>
        <Button
          variant="outline"
          size="sm"
          disabled={!next || busy}
          onClick={() => next && go(next.id)}
        >
          Next job
        </Button>
      </nav>
      <RoleBuilder
        key={role.id}
        role={role}
        progress={progress.roles[role.id] ?? emptyRole}
        onChange={(change) => updateRole(role.id, change)}
        questions={questions}
        bullets={bullets}
        busy={busy}
        saving={saving}
        saveError={saveError?.roleId === role.id ? saveError.message : null}
        onAdd={(texts) => void addToRole(texts)}
      />
    </div>
  );
}

function Note({ children }: { children: ReactNode }) {
  return (
    <p className="bg-muted/50 max-w-3xl rounded-lg border px-3 py-2 text-sm" role="note">
      {children}
    </p>
  );
}

function BuilderSkeleton() {
  return (
    <div aria-busy className="max-w-3xl space-y-3">
      <span className="sr-only">Loading</span>
      <Skeleton className="h-7 w-48" />
      <Skeleton className="h-4 w-72" />
      <Skeleton className="h-24 w-full" />
    </div>
  );
}
