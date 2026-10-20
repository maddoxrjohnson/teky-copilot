import type { Metadata } from "next";
import { Suspense } from "react";

import { ApplicationWorkspace } from "@/components/applications/application-workspace";

export const metadata: Metadata = { title: "Application" };
// The shell reads the pathname, which for an application id only exists at request time.
export const instant = false;

export default function ApplicationPage({ params }: PageProps<"/applications/[id]">) {
  return (
    <Suspense>
      <Workspace params={params} />
    </Suspense>
  );
}

async function Workspace({ params }: Pick<PageProps<"/applications/[id]">, "params">) {
  const { id } = await params;
  return <ApplicationWorkspace id={id} />;
}
