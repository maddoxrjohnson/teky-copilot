import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Button } from "@/components/ui/button";

import { ExternalLink } from "./external-link";

describe("ExternalLink", () => {
  it("opens in a new tab and says so", () => {
    render(<ExternalLink href="https://acme.example/jobs/42">Open posting</ExternalLink>);

    const link = screen.getByRole("link", {
      // jsdom drops the space before the hint; browsers keep it.
      name: /^Open posting ?\(opens in a new tab\)$/,
    });
    expect(link).toHaveAttribute("href", "https://acme.example/jobs/42");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noreferrer");
  });

  it("takes its own wording and works as a button", () => {
    render(
      <Button asChild>
        <ExternalLink href="/resume.pdf" newTabHint="(opens the PDF in a new tab)">
          Resume
        </ExternalLink>
      </Button>,
    );

    expect(
      screen.getByRole("link", { name: /^Resume ?\(opens the PDF in a new tab\)$/ }),
    ).toHaveAttribute("data-slot", "button");
  });
});
