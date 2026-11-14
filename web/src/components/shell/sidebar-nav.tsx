"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

import { cn } from "@/lib/utils";

import { isActive, useNavItems } from "./nav-items";

export function SidebarNav({ className }: { className?: string }) {
  const pathname = usePathname();
  const navItems = useNavItems();

  return (
    <nav aria-label="Main" className={className}>
      <ul className="flex gap-1 md:flex-col">
        {navItems.map(({ href, label, icon: Icon, shortcut }) => {
          const active = isActive(pathname, href);
          return (
            <li key={href}>
              <Link
                href={href}
                aria-current={active ? "page" : undefined}
                aria-keyshortcuts={`g ${shortcut}`}
                className={cn(
                  "flex items-center gap-2 rounded-md px-3 py-2 text-sm whitespace-nowrap transition-colors",
                  "focus-visible:ring-ring/50 focus-visible:ring-3 focus-visible:outline-none",
                  active
                    ? "bg-sidebar-accent text-sidebar-accent-foreground font-medium"
                    : "text-muted-foreground hover:bg-sidebar-accent/60 hover:text-sidebar-foreground",
                )}
              >
                <Icon className="size-4 shrink-0" aria-hidden />
                {label}
                <kbd
                  aria-hidden
                  className="text-muted-foreground ml-auto hidden font-mono text-[11px] md:inline"
                >
                  g {shortcut}
                </kbd>
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}
