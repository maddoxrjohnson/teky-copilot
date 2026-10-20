import { describe, expect, it } from "vitest";

import { DESCRIPTION_LIMIT, extractDescription, readableText } from "../src/page/description";
import { load } from "./load";

describe("extractDescription", () => {
  it("reads LinkedIn's description box and only that", () => {
    load("linkedin-job-view");
    const found = extractDescription();
    expect(found?.found).toBe("known");
    expect(found?.text).toBe(
      [
        "About the job",
        "Brindle Systems builds the routing software behind regional freight carriers.",
        "As a platform engineer you will run the Kubernetes clusters our services ship to, automate upgrades in Python and Go, and keep the CI runners fast.",
        "- A CS degree or equivalent experience",
        "- Some Python or Go, and comfort on a Linux shell",
      ].join("\n"),
    );
    // Nothing from the search box, the form, the sidebar, scripts, hidden text or buttons.
    for (const elsewhere of [
      "platform engineer\n",
      "555-0100",
      "Quillon",
      "tracked",
      "Hidden",
      "See more",
    ]) {
      expect(found?.text).not.toContain(elsewhere);
    }
  });

  it("reads Indeed's description", () => {
    load("indeed-viewjob");
    const found = extractDescription();
    expect(found?.found).toBe("known");
    expect(found?.text.split("\n")).toEqual([
      "What you'll do",
      expect.stringContaining("Write and test the Django services"),
      "What you'll need",
      "- Python and SQL",
      "- Git",
    ]);
  });

  it("falls back to the biggest block of prose in the main content", () => {
    load("hiring-cafe-job");
    const found = extractDescription();
    expect(found?.found).toBe("fallback");
    expect(found?.text).toMatch(/^Tallow Health makes the scheduling app/);
    expect(found?.text).toContain("- Write tests you would want to inherit");
    expect(found?.text).not.toContain("Entry level");
  });

  it("prefers the board's own container over a broader match earlier on the page", () => {
    const snippet = "Another listing's teaser that runs on for a while. ".repeat(6);
    const posting = "The posting the user has open, with what the role involves. ".repeat(6);
    document.body.innerHTML =
      `<ul><li class="job-card"><div class="job-description-snippet">${snippet}</div></li></ul>` +
      `<div class="jobs-description__content"><p>${posting}</p></div>`;
    const found = extractDescription();
    expect(found?.text).toBe(posting.trim());
  });

  it("finds nothing on a page without a posting", () => {
    document.body.innerHTML =
      "<main><h1>Jobs</h1><p>Search for jobs.</p></main><p>" + "x".repeat(500) + "</p>";
    expect(extractDescription()).toBeNull();
  });

  it("stops at the length the API takes", () => {
    document.body.innerHTML = `<div id="jobDescriptionText"><p>${"word ".repeat(10_000)}</p></div>`;
    expect(extractDescription()?.text).toHaveLength(DESCRIPTION_LIMIT);
  });

  it("keeps a line per paragraph and list item", () => {
    document.body.innerHTML = "<div id='d'><p>One</p>two<br>three<ul><li>four</li></ul></div>";
    expect(readableText(document.body.firstElementChild as Element)).toBe(
      "One\ntwo\nthree\n- four",
    );
  });
});
