"use client";

import Link from "next/link";

import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { usePendingReviewCount } from "@/lib/queries/review-items";

export function PendingReviewCount() {
  const { data: count, isPending, isError } = usePendingReviewCount();

  if (isPending) return <Skeleton className="h-6 w-20 rounded-full" />;
  if (isError) return null;

  return (
    <Badge variant={count > 0 ? "default" : "secondary"} asChild>
      <Link href="/review" aria-label={`${count} pending review`}>
        {count} pending
      </Link>
    </Badge>
  );
}
