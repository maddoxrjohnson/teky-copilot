"use client";

import { useEffect, useEffectEvent, useRef, useState } from "react";

import type { ReviewItem } from "@/lib/api/types";
import { isTypingTarget } from "@/lib/keyboard";

/**
 * Roving focus and single-key shortcuts for the review queue. Decisions (a, r, o) only act on
 * the row that holds focus, so a stray keystroke elsewhere on the page never approves anything.
 */
export function useQueueKeyboard({
  ordered,
  paused,
  onApprove,
  onReject,
  onOpen,
}: {
  ordered: ReviewItem[];
  paused: boolean;
  onApprove: (item: ReviewItem) => void;
  onReject: (item: ReviewItem) => void;
  onOpen: (item: ReviewItem) => void;
}) {
  const [index, setIndex] = useState(0);
  const rows = useRef(new Map<string, HTMLElement>());
  const leaving = useRef<string | null>(null);
  const selectedIndex = Math.max(0, Math.min(index, ordered.length - 1));
  const selected = ordered.at(selectedIndex);

  function focusRow(next: number) {
    const item = ordered[Math.max(0, Math.min(next, ordered.length - 1))];
    if (item) rows.current.get(item.id)?.focus();
  }

  // A decided item leaves the list; once it has, hand focus to whatever slid into its place.
  useEffect(() => {
    if (leaving.current === null || ordered.some((item) => item.id === leaving.current)) return;
    leaving.current = null;
    if (ordered.length) rows.current.get(ordered[selectedIndex].id)?.focus();
  }, [ordered, selectedIndex]);

  const onKeyDown = useEffectEvent((event: KeyboardEvent) => {
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
    if (isTypingTarget(event.target) || paused || !selected) return;

    const focused = ordered.find((item) =>
      rows.current.get(item.id)?.contains(document.activeElement),
    );
    const current = ordered.indexOf(focused ?? selected);

    switch (event.key) {
      // The first j/k lands on the selected row; after that it moves.
      case "j":
        focusRow(focused ? current + 1 : current);
        break;
      case "k":
        focusRow(focused ? current - 1 : current);
        break;
      // Arrows only steer once focus is in the list, so they still scroll the page otherwise.
      case "ArrowDown":
      case "ArrowUp":
        if (!focused) return;
        focusRow(event.key === "ArrowDown" ? current + 1 : current - 1);
        break;
      case "a":
        if (!focused) return;
        if (!event.repeat) onApprove(focused);
        break;
      case "r":
        if (!focused) return;
        if (!event.repeat) onReject(focused);
        break;
      case "o":
        if (!focused) return;
        onOpen(focused);
        break;
      case "Enter":
        // Enter on a row's own buttons and links does their thing, not this.
        if (!focused || event.target !== rows.current.get(focused.id)) return;
        onOpen(focused);
        break;
      default:
        return;
    }
    event.preventDefault();
  });

  useEffect(() => {
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  return {
    selected,
    /** Props that make a row part of the roving focus group. */
    rowProps(item: ReviewItem) {
      return {
        ref: (node: HTMLElement | null) => {
          if (node) rows.current.set(item.id, node);
          else rows.current.delete(item.id);
        },
        tabIndex: item.id === selected?.id ? 0 : -1,
        onFocus: () => setIndex(ordered.indexOf(item)),
      };
    },
    /** Call before deciding an item so focus follows once it leaves the list. */
    followDecision(id: string) {
      leaving.current = id;
    },
    focusSelected() {
      focusRow(selectedIndex);
    },
  };
}
