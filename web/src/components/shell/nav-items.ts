import {
  BriefcaseIcon,
  ChartNoAxesColumnIcon,
  FileUserIcon,
  InboxIcon,
  MailIcon,
  MessageCircleQuestionMarkIcon,
  SendIcon,
  SettingsIcon,
  ThumbsUpIcon,
  type LucideIcon,
} from "lucide-react";

import { useAppSettings } from "@/lib/queries/settings";

export type NavItem = { href: string; label: string; icon: LucideIcon; shortcut: string };

export const navItems: NavItem[] = [
  { href: "/review", label: "Review queue", icon: InboxIcon, shortcut: "r" },
  { href: "/applications", label: "Applications", icon: SendIcon, shortcut: "a" },
  {
    href: "/questions",
    label: "Open questions",
    icon: MessageCircleQuestionMarkIcon,
    shortcut: "q",
  },
  { href: "/jobs", label: "Jobs", icon: BriefcaseIcon, shortcut: "j" },
  { href: "/rate", label: "Rate jobs", icon: ThumbsUpIcon, shortcut: "t" },
  { href: "/outreach", label: "Outreach", icon: MailIcon, shortcut: "o" },
  { href: "/resume", label: "Resume", icon: FileUserIcon, shortcut: "c" },
  { href: "/analytics", label: "Analytics", icon: ChartNoAxesColumnIcon, shortcut: "n" },
  { href: "/settings", label: "Settings", icon: SettingsIcon, shortcut: "s" },
];

const withoutOutreach = navItems.filter((i) => i.href !== "/outreach");

/** The nav as this install has it: Outreach shows until settings say it's switched off. */
export function useNavItems() {
  const outreach = useAppSettings().data?.outreach_enabled ?? true;
  return outreach ? navItems : withoutOutreach;
}

export function isActive(pathname: string, href: string) {
  return pathname === href || pathname.startsWith(`${href}/`);
}
