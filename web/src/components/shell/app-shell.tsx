import Link from "next/link";
import type { ReactNode } from "react";

import { HealthBadge } from "@/components/health-badge";
import { cn } from "@/lib/utils";

import { AnswersBanner } from "./answers-banner";
import { DemoBanner } from "./demo-banner";
import { GmailBanner } from "./gmail-banner";
import { GoShortcuts } from "./go-shortcuts";
import { OnboardingRedirect } from "./onboarding-redirect";
import { PendingReviewCount } from "./pending-review-count";
import { SidebarNav } from "./sidebar-nav";
import { ThemeToggle } from "./theme-toggle";

export function AppShell({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-dvh flex-col md:flex-row">
      <a
        href="#main"
        className="bg-background focus:ring-ring/50 sr-only z-50 rounded-md px-3 py-2 text-sm focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:ring-3"
      >
        Skip to content
      </a>
      <aside
        aria-label="Sidebar"
        className="bg-sidebar hidden w-60 shrink-0 flex-col gap-6 border-r px-3 py-5 md:flex"
      >
        <Brand className="px-3" />
        <SidebarNav />
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="bg-background/90 sticky top-0 z-10 border-b backdrop-blur">
          <DemoBanner />
          <GmailBanner />
          <AnswersBanner />
          <div className="flex h-14 items-center gap-3 px-4 md:px-8">
            <Brand className="md:hidden" />
            <div className="ml-auto flex items-center gap-2">
              <PendingReviewCount />
              <HealthBadge />
              <ThemeToggle />
            </div>
          </div>
          <SidebarNav className="overflow-x-auto px-2 pb-2 md:hidden" />
        </header>
        <main id="main" tabIndex={-1} className="flex-1 px-4 py-6 focus:outline-none md:px-8">
          {children}
        </main>
      </div>
      <GoShortcuts />
      <OnboardingRedirect />
    </div>
  );
}

function Brand({ className }: { className?: string }) {
  return (
    <Link
      href="/review"
      className={cn(
        "focus-visible:ring-ring/50 rounded-md font-semibold tracking-tight focus-visible:ring-3 focus-visible:outline-none",
        className,
      )}
    >
      Teky
    </Link>
  );
}
