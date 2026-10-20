import {
  BriefcaseIcon,
  ChartNoAxesColumnIcon,
  FileUserIcon,
  InboxIcon,
  MailIcon,
  SendIcon,
  SettingsIcon,
  type LucideIcon,
} from "lucide-react";

export type NavItem = { href: string; label: string; icon: LucideIcon; shortcut: string };

export const navItems: NavItem[] = [
  { href: "/review", label: "Review queue", icon: InboxIcon, shortcut: "r" },
  { href: "/applications", label: "Applications", icon: SendIcon, shortcut: "a" },
  { href: "/jobs", label: "Jobs", icon: BriefcaseIcon, shortcut: "j" },
  { href: "/outreach", label: "Outreach", icon: MailIcon, shortcut: "o" },
  { href: "/resume", label: "Resume", icon: FileUserIcon, shortcut: "c" },
  { href: "/analytics", label: "Analytics", icon: ChartNoAxesColumnIcon, shortcut: "n" },
  { href: "/settings", label: "Settings", icon: SettingsIcon, shortcut: "s" },
];

export function isActive(pathname: string, href: string) {
  return pathname === href || pathname.startsWith(`${href}/`);
}
