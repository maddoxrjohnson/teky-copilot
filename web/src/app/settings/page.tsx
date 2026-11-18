import type { Metadata } from "next";
import Link from "next/link";

import { PageHeader } from "@/components/page-header";
import { SettingsView } from "@/components/settings/settings-view";
import { Watchlist } from "@/components/settings/watchlist";
import { Button } from "@/components/ui/button";

export const metadata: Metadata = { title: "Settings" };

export default function SettingsPage() {
  return (
    <>
      <PageHeader
        title="Settings"
        description="Search preferences and how Teky runs."
        actions={
          <Button size="sm" variant="outline" asChild>
            <Link href="/settings/answers">Your answers</Link>
          </Button>
        }
      />
      <div className="max-w-3xl space-y-6">
        <SettingsView />
        <Watchlist />
      </div>
    </>
  );
}
