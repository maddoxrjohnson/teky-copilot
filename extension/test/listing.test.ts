import { describe, expect, it } from "vitest";

import { applyButton, listingLocation } from "../src/page/listing";
import { load } from "./load";

const LISTING = "https://www.linkedin.com/jobs/view/4012345678/";

const topCard = (inner: string) => {
  document.body.innerHTML = `<main><div class="job-details-jobs-unified-top-card">
    <h1>Platform Engineer, New Grad</h1>
    <div class="job-details-jobs-unified-top-card__company-name"><a href="/company/x/">Brindle Systems</a></div>
    ${inner}
  </div></main>`;
};

describe("listingLocation", () => {
  it("reads the place off LinkedIn's top card, with its workplace", () => {
    load("linkedin-job-view");
    expect(listingLocation()).toBe("Columbus, OH (Hybrid)");
  });

  it("skips the posting's age and applicant count", () => {
    topCard(`<div class="job-details-jobs-unified-top-card__tertiary-description-container">
      <span>Austin, TX</span><span> · </span><span>Reposted 3 days ago</span><span> · </span>
      <span>Over 100 applicants</span></div>`);
    expect(listingLocation()).toBe("Austin, TX");
  });

  it("is null when the page shows no place", () => {
    topCard("<p>2 days ago · 40 applicants</p>");
    expect(listingLocation()).toBeNull();
  });
});

describe("applyButton", () => {
  it("tells Easy Apply apart from the company's own Apply", () => {
    topCard(`<div class="jobs-apply-button--top-card">
      <button class="jobs-apply-button artdeco-button" aria-label="Easy Apply to Platform Engineer">
        <span>Easy Apply</span></button></div>`);
    expect(applyButton(LISTING)).toEqual({ kind: "easy_apply", url: null });

    topCard(`<div class="jobs-apply-button--top-card">
      <button class="jobs-apply-button" role="link" aria-label="Apply to Platform Engineer on company website">
        <span>Apply</span></button></div>`);
    expect(applyButton(LISTING)).toEqual({ kind: "external", url: null });
  });

  it("takes the company's page from LinkedIn's redirect without following it", () => {
    const target = "https://boards.greenhouse.io/brindle/jobs/4400?gh_src=linkedin";
    topCard(
      `<a class="jobs-apply-button" href="/jobs/view/externalApply/4012345678?url=${encodeURIComponent(target)}">Apply</a>`,
    );
    expect(applyButton(LISTING)).toEqual({ kind: "external", url: target });
  });

  it("drops a link that only leads back to LinkedIn", () => {
    topCard(
      `<a class="jobs-apply-button" href="https://www.linkedin.com/jobs/apply/4012345678">Apply</a>`,
    );
    expect(applyButton(LISTING)).toEqual({ kind: "external", url: null });
  });

  it("finds the button by its text when LinkedIn renames its classes", () => {
    topCard('<div><button type="button">Easy Apply</button><button>Save</button></div>');
    expect(applyButton(LISTING)).toEqual({ kind: "easy_apply", url: null });
  });

  it("reads nothing off pages that aren't LinkedIn's, or with no button", () => {
    topCard('<button class="jobs-apply-button">Easy Apply</button>');
    expect(applyButton("https://www.indeed.com/viewjob?jk=0123456789abcdef")).toBeNull();
    topCard("<p>You applied 2 days ago</p>");
    expect(applyButton(LISTING)).toBeNull();
  });
});
