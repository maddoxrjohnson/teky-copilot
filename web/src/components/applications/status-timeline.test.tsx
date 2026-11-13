import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { makeEvent } from "@/test/fixtures";
import { renderWithProviders } from "@/test/render";

import { StatusTimeline } from "./status-timeline";

describe("StatusTimeline", () => {
  it("names what a hand-off window couldn't fill", () => {
    renderWithProviders(
      <StatusTimeline
        events={[
          makeEvent({
            kind: "handoff_unfilled",
            payload: {
              fields: [
                "Military Branch: couldn't be filled in",
                "Sex: the page shows a different value",
              ],
            },
          }),
        ]}
      />,
    );

    expect(screen.getByText("Left 2 answers for you to fill in the window")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Military Branch: couldn't be filled in · Sex: the page shows a different value",
      ),
    ).toBeInTheDocument();
  });

  it("says why the resume is on hold", () => {
    renderWithProviders(
      <StatusTimeline
        events={[
          makeEvent({
            kind: "tailoring_skipped",
            payload: { reason: "no resume uploaded yet: upload one in Settings" },
          }),
        ]}
      />,
    );

    expect(screen.getByText("Resume on hold")).toBeInTheDocument();
    expect(screen.getByText("no resume uploaded yet: upload one in Settings")).toBeInTheDocument();
  });
});
