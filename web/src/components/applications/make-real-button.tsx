"use client";

import { Button } from "@/components/ui/button";
import type { Application } from "@/lib/api/types";
import { useMakeApplicationReal } from "@/lib/queries/applications";

export function MakeRealButton({ application }: { application: Application }) {
  const makeReal = useMakeApplicationReal(application.id);

  return (
    <Button
      variant="outline"
      size="sm"
      onClick={() => makeReal.mutate()}
      disabled={makeReal.isPending}
    >
      Make this a real application
    </Button>
  );
}
