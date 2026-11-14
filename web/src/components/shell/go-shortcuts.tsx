"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef } from "react";

import { isTypingTarget } from "@/lib/keyboard";

import { useNavItems } from "./nav-items";

const CHORD_TIMEOUT_MS = 1000;

/**
 * Vim/GitHub-style "g <key>" navigation. Ignored while typing in a field.
 *
 * Listens in the capture phase and marks the second key of a chord as handled, so page
 * shortcuts can skip it by checking `event.defaultPrevented`.
 */
export function GoShortcuts() {
  const router = useRouter();
  const navItems = useNavItems();
  // Kept outside the effect so a "g" survives the effect rerunning when settings load.
  const pendingSince = useRef(0);

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.metaKey || event.ctrlKey || event.altKey || isTypingTarget(event.target)) return;

      if (pendingSince.current && Date.now() - pendingSince.current < CHORD_TIMEOUT_MS) {
        pendingSince.current = 0;
        event.preventDefault();
        const item = navItems.find((i) => i.shortcut === event.key);
        if (item) router.push(item.href);
        return;
      }
      pendingSince.current = event.key === "g" ? Date.now() : 0;
    }

    window.addEventListener("keydown", onKeyDown, { capture: true });
    return () => window.removeEventListener("keydown", onKeyDown, { capture: true });
  }, [router, navItems]);

  return null;
}
