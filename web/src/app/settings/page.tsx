import type { Metadata } from "next";

import { PageHeader } from "@/components/page-header";
import { SettingsView } from "@/components/settings/settings-view";
import { Watchlist } from "@/components/settings/watchlist";

export const metadata: Metadata = { title: "Settings" };

export default function SettingsPage() {
  return (
    <>
      <PageHeader title="Settings" description="Search preferences and how Teky runs." />
      <div className="max-w-3xl space-y-6">
        <SettingsView />
        <Watchlist />
      </div>
    </>
  );
}
