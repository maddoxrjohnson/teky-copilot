"use client";

import { usePathname, useRouter } from "next/navigation";
import { useEffect, useRef } from "react";

import { useOnboarding } from "@/lib/queries/onboarding";
import { useAppSettings } from "@/lib/queries/settings";

import { ANSWERS_PATH } from "./answers-banner";

const SENT = "teky.onboarding-sent";

function sentAlready() {
  try {
    return sessionStorage.getItem(SENT) === "1";
  } catch {
    return false;
  }
}

function rememberSent() {
  try {
    sessionStorage.setItem(SENT, "1");
  } catch {
    // Without storage the ref below still keeps it to once per page load.
  }
}

/**
 * Sends a new install to the setup wizard. Once per tab, so a profile file that won't load
 * can't keep him out of the dashboard.
 */
export function OnboardingRedirect() {
  const router = useRouter();
  const pathname = usePathname();
  const settings = useAppSettings();
  const onboarding = useOnboarding();
  const sent = useRef(false);
  // isSuccess, not data: a failed refetch keeps old data, and an error means do nothing.
  const needed =
    settings.isSuccess &&
    !settings.data.demo &&
    onboarding.isSuccess &&
    (!onboarding.data.profile || !onboarding.data.preferences) &&
    // The setup step links to the answers page in a new tab, which mustn't be sent back.
    pathname !== "/onboarding" &&
    pathname !== ANSWERS_PATH;

  useEffect(() => {
    if (!needed || sent.current) return;
    sent.current = true;
    if (sentAlready()) return;
    rememberSent();
    router.replace("/onboarding");
  }, [needed, router]);

  return null;
}
