"use client";

import { useSearchParams } from "next/navigation";
import { useRef, type RefObject } from "react";

import { ErrorState } from "@/components/error-state";
import { Pagination } from "@/components/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import type { OutreachStatus } from "@/lib/api/types";
import { formatDateTime } from "@/lib/format";
import { usePageParam } from "@/lib/hooks/use-page-param";
import { useSetSearchParams } from "@/lib/hooks/use-set-search-params";
import { useOutreachDraft, useOutreachDrafts } from "@/lib/queries/outreach-drafts";

import { ChannelBadge, OutreachStatusBadge, headline } from "./badges";
import { OutreachDrawer } from "./outreach-drawer";

const PAGE_SIZE = 25;

const tabs: { value: OutreachStatus | "all"; label: string }[] = [
  { value: "pending_review", label: "Pending review" },
  { value: "draft", label: "Drafts" },
  { value: "approved", label: "Approved" },
  { value: "scheduled", label: "Scheduled" },
  { value: "sent", label: "Sent" },
  { value: "replied", label: "Replied" },
  { value: "bounced", label: "Bounced" },
  { value: "failed", label: "Needs a check" },
  { value: "rejected", label: "Rejected" },
  { value: "cancelled", label: "Cancelled" },
  { value: "all", label: "All" },
];

export function OutreachBrowser() {
  const searchParams = useSearchParams();
  const setParams = useSetSearchParams();
  const status =
    tabs.find((tab) => tab.value === searchParams.get("status"))?.value ?? "pending_review";
  const { offset, setOffset } = usePageParam(PAGE_SIZE);
  const activeTab = useRef<HTMLButtonElement>(null);

  return (
    <Tabs
      value={status}
      onValueChange={(value) =>
        setParams({ status: value === "pending_review" ? null : value, page: null, draft: null })
      }
    >
      <div className="-mx-4 overflow-x-auto px-4 pb-1 md:mx-0 md:px-0">
        <TabsList>
          {tabs.map((tab) => (
            <TabsTrigger
              key={tab.value}
              value={tab.value}
              ref={tab.value === status ? activeTab : undefined}
            >
              {tab.label}
            </TabsTrigger>
          ))}
        </TabsList>
      </div>
      {tabs.map((tab) => (
        <TabsContent key={tab.value} value={tab.value} className="pt-2">
          {tab.value === status && (
            <DraftList
              status={status}
              offset={offset}
              onOffsetChange={setOffset}
              focusAfterDecision={activeTab}
            />
          )}
        </TabsContent>
      ))}
    </Tabs>
  );
}

function DraftList({
  status,
  offset,
  onOffsetChange,
  focusAfterDecision,
}: {
  status: OutreachStatus | "all";
  offset: number;
  onOffsetChange: (offset: number) => void;
  focusAfterDecision: RefObject<HTMLElement | null>;
}) {
  const searchParams = useSearchParams();
  const setParams = useSetSearchParams();
  const openId = searchParams.get("draft");
  const setOpenId = (id: string | null) => setParams({ draft: id });

  const drafts = useOutreachDrafts({
    limit: PAGE_SIZE,
    offset,
    ...(status !== "all" && { status }),
  });
  const onPage = drafts.data?.items.find((draft) => draft.id === openId);
  // Drafts linked from the review queue may not be on this page or tab.
  const linked = useOutreachDraft(openId !== null && drafts.isSuccess && !onPage ? openId : null);
  const open = onPage ?? linked.data ?? null;

  if (drafts.isError) {
    return (
      <ErrorState
        title="Couldn’t load outreach drafts."
        error={drafts.error}
        onRetry={drafts.refetch}
      />
    );
  }

  return (
    <>
      <div className="rounded-lg border" aria-busy={drafts.isFetching}>
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="w-24">Channel</TableHead>
              <TableHead>Message</TableHead>
              <TableHead className="hidden lg:table-cell">To</TableHead>
              <TableHead className="hidden sm:table-cell">Status</TableHead>
              <TableHead className="hidden md:table-cell">Updated</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {drafts.isPending ? (
              Array.from({ length: 4 }, (_, row) => (
                <TableRow key={row}>
                  <TableCell>
                    <Skeleton className="h-5 w-16" />
                  </TableCell>
                  <TableCell>
                    <Skeleton className="h-4 w-full max-w-80" />
                  </TableCell>
                  <TableCell className="hidden lg:table-cell">
                    <Skeleton className="h-4 w-28" />
                  </TableCell>
                  <TableCell className="hidden sm:table-cell">
                    <Skeleton className="h-5 w-20" />
                  </TableCell>
                  <TableCell className="hidden md:table-cell">
                    <Skeleton className="h-4 w-24" />
                  </TableCell>
                </TableRow>
              ))
            ) : drafts.data.items.length === 0 ? (
              <TableRow>
                <TableCell colSpan={5} className="text-muted-foreground h-32 text-center">
                  {status === "pending_review"
                    ? "No outreach is waiting on you."
                    : "No outreach drafts here."}
                </TableCell>
              </TableRow>
            ) : (
              drafts.data.items.map((draft) => (
                <TableRow
                  key={draft.id}
                  className="cursor-pointer"
                  onClick={(event) => {
                    if ((event.target as HTMLElement).closest("button")) return;
                    setOpenId(draft.id);
                  }}
                >
                  <TableCell>
                    <ChannelBadge channel={draft.channel} />
                  </TableCell>
                  <TableCell className="w-full max-w-0">
                    <button
                      type="button"
                      onClick={() => setOpenId(draft.id)}
                      className="focus-visible:ring-ring/50 block w-full truncate rounded-sm text-left font-medium hover:underline focus-visible:ring-3 focus-visible:outline-none"
                    >
                      {headline(draft)}
                    </button>
                    <p className="text-muted-foreground truncate text-xs">{draft.body}</p>
                  </TableCell>
                  <TableCell className="hidden lg:table-cell">
                    <span className="block">{draft.recipient.full_name}</span>
                    <span className="text-muted-foreground block text-xs">
                      {draft.recipient.company_name}
                    </span>
                  </TableCell>
                  <TableCell className="hidden sm:table-cell">
                    <OutreachStatusBadge status={draft.status} />
                  </TableCell>
                  <TableCell className="text-muted-foreground hidden md:table-cell">
                    {formatDateTime(draft.updated_at)}
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </div>

      {drafts.data && (
        <Pagination
          label="Outreach pages"
          total={drafts.data.total}
          limit={PAGE_SIZE}
          offset={offset}
          onOffsetChange={onOffsetChange}
        />
      )}

      <OutreachDrawer
        draft={open}
        onOpenChange={(isOpen) => !isOpen && setOpenId(null)}
        focusAfterDecision={focusAfterDecision}
      />
    </>
  );
}
