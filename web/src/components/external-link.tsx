import type { ComponentProps } from "react";

/** A link that opens in a new tab and says so to screen readers. */
export function ExternalLink({
  children,
  newTabHint = "(opens in a new tab)",
  ...props
}: Omit<ComponentProps<"a">, "target" | "rel"> & { newTabHint?: string }) {
  return (
    <a target="_blank" rel="noreferrer" {...props}>
      {children}
      <span className="sr-only"> {newTabHint}</span>
    </a>
  );
}
