import { beforeEach, describe, expect, it } from "vitest";

import {
  applyButton,
  isPlatform,
  linkedInJobId,
  listingLocation,
  listingTitleCompany,
} from "../src/page/listing";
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

describe("listingTitleCompany", () => {
  beforeEach(() => {
    document.title = "";
  });

  it("takes the tab's title on a job's own page, where every link leads back to it", () => {
    // As IBM's listing drew it, with another extension's banner on top.
    const page = "https://www.linkedin.com/jobs/view/4470898831/";
    const self = (text: string) => `<a href="${page}">${text}</a>`;
    document.body.innerHTML = `<main>
      <h1 style="font-size: 28px">Good Match, Continue to Make it Unmissable.</h1>
      <h2>0 notifications</h2>
      <div>${self("$100.8K/yr - $151.2K/yr")}${self("Hybrid")}${self("Full-time")}</div>
      <h2 style="font-size: 20px">People you can reach out to</h2>${self("Show all")}
      <h2 style="font-size: 20px">About the job</h2>${self("3 reactions")}
    </main>`;
    document.title = "(2) Entry Level Software Developer 2027 - Durham | IBM | LinkedIn";
    expect(listingTitleCompany(page)).toEqual({
      title: "Entry Level Software Developer 2027 - Durham",
      company: "IBM",
    });

    document.title = "Engineer | Backend | IBM | LinkedIn";
    expect(listingTitleCompany(page)).toEqual({ title: "Engineer | Backend", company: "IBM" });
  });

  it("never trusts the tab's title beside a search, where it can name the last job", () => {
    document.body.innerHTML = `<div><a href="/company/ibm/">IBM</a>
      <a href="/jobs/view/4012345678/">Data Engineer</a></div>`;
    document.title = "Platform Engineer | Brindle Systems | LinkedIn";
    expect(
      listingTitleCompany("https://www.linkedin.com/jobs/search/?currentJobId=4012345678"),
    ).toEqual({ title: "Data Engineer", company: "IBM" });
  });

  const SEARCH = "https://www.linkedin.com/jobs/search/?currentJobId=4012345678&keywords=engineer";

  it("reads the job id from a listing or the job open beside a search", () => {
    expect(linkedInJobId(LISTING)).toBe("4012345678");
    expect(
      linkedInJobId("https://www.linkedin.com/jobs/view/platform-engineer-at-x-4012345678"),
    ).toBe("4012345678");
    expect(linkedInJobId(SEARCH)).toBe("4012345678");
    expect(linkedInJobId("https://www.linkedin.com/feed/")).toBeNull();
  });

  it("reads LinkedIn's top card", () => {
    load("linkedin-job-view");
    expect(listingTitleCompany(LISTING)).toEqual({
      title: "Platform Engineer, New Grad",
      company: "Brindle Systems",
    });
  });

  it("finds the open job beside a search without LinkedIn's class names", () => {
    document.body.innerHTML = `<main>
      <ul>
        <li><a href="/jobs/view/4099999999/"><strong>Data Analyst</strong></a>
          <span><a href="/company/other/">Other Co</a></span></li>
        <li><a href="/jobs/view/4012345678/?trk=x"><span aria-hidden="true">Software Engineer</span>
          <span class="visually-hidden">Software Engineer with verification</span></a>
          <div><img alt="IBM logo"><span>IBM</span></div></li>
      </ul>
      <section><div class="x9f2a"><div><a href="/company/ibm/life/"><img alt="IBM logo"></a>
        <a href="/company/ibm/">IBM</a></div>
        <h1><a href="/jobs/view/4012345678/">Software Engineer</a></h1></div></section>
    </main>`;
    expect(listingTitleCompany(SEARCH)).toEqual({ title: "Software Engineer", company: "IBM" });
  });

  it("skips the pay, place and age a job's link carries before its title", () => {
    document.body.innerHTML = `<ul><li>
      <a href="/jobs/view/4012345678/" aria-label="Entry Level Software Developer 2027 - Durham with verification">
        <div><strong>$100.8K/yr - $151.2K/yr</strong></div>
        <div><span aria-hidden="true">Entry Level Software Developer 2027 - Durham</span></div>
        <div>IBM</div><div>Durham, NC (Hybrid)</div><div>2 days ago</div>
      </a><div><img alt="IBM logo"></div></li></ul>`;
    expect(listingTitleCompany(SEARCH)).toEqual({
      title: "Entry Level Software Developer 2027 - Durham",
      company: "IBM",
    });

    document.body.innerHTML = `<div><a href="/company/ibm/">IBM</a>
      <a href="/jobs/view/4012345678/"><strong>$40/hr</strong><span aria-hidden="true">Data Engineer</span></a></div>`;
    expect(listingTitleCompany(SEARCH).title).toBe("Data Engineer");
  });

  it("takes the largest text, never a label like Full-time", () => {
    document.body.innerHTML = `<ul><li><div>
        <a href="/jobs/view/4012345678/"><strong style="font-size: 14px">Full-time</strong>
          <span aria-hidden="true" style="font-size: 16px">Software Developer</span></a>
        <a href="/company/ibm/">IBM</a></div></li></ul>
      <section><div><a href="/company/ibm/">IBM</a>
        <div><a href="/jobs/view/4012345678/" style="font-size: 24px">Entry Level Software Developer 2027 - Durham</a></div>
        <ul><li><span>Hybrid</span></li><li><strong>Full-time</strong></li><li><span>Entry level</span></li></ul>
      </div></section>`;
    expect(listingTitleCompany(SEARCH)).toEqual({
      title: "Entry Level Software Developer 2027 - Durham",
      company: "IBM",
    });

    document.body.innerHTML = `<div><a href="/company/ibm/">IBM</a>
      <a href="/jobs/view/4012345678/"><strong>Full-time</strong><span aria-hidden="true">Data Engineer</span></a></div>`;
    expect(listingTitleCompany(SEARCH).title).toBe("Data Engineer");
  });

  it("passes over another extension's banner for the job's own link", () => {
    document.body.innerHTML = `<section><div><a href="/company/ibm/">IBM</a>
      <h1 style="font-size: 28px">Good Match, Continue to Make it Unmissable.</h1>
      <a href="/jobs/view/4012345678/" style="font-size: 24px">Entry Level Software Developer 2027 - Durham</a>
    </div></section>`;
    expect(listingTitleCompany(SEARCH).title).toBe("Entry Level Software Developer 2027 - Durham");
  });

  it("never takes the company of another job in the list", () => {
    document.body.innerHTML = `<ul>
      <li><a href="/jobs/view/4099999999/">Data Analyst</a><a href="/company/other/">Other Co</a></li>
      <li><div><a href="/jobs/view/4012345678/">Software Engineer</a></div></li>
    </ul>`;
    document.title = "Software Engineer jobs | LinkedIn";
    expect(listingTitleCompany(SEARCH)).toEqual({ title: "Software Engineer", company: null });
  });

  it("falls back on the logo, then on the tab's title", () => {
    document.body.innerHTML = `<div><img alt="IBM logo"><h1>Software Engineer</h1></div>`;
    expect(listingTitleCompany(LISTING).company).toBe("IBM");

    document.body.innerHTML = "<main></main>";
    document.title = "(3) Software Engineer | IBM | LinkedIn";
    expect(listingTitleCompany(LISTING)).toEqual({ title: "Software Engineer", company: "IBM" });
  });

  it("reads nothing off pages that aren't LinkedIn's", () => {
    document.body.innerHTML = "<h1>Software Engineer</h1>";
    expect(listingTitleCompany("https://jobs.lever.co/x/1")).toEqual({
      title: null,
      company: null,
    });
  });
});

describe("isPlatform", () => {
  it("knows the job boards Teky never acts on, under any subdomain or country", () => {
    for (const url of [
      "https://www.linkedin.com/jobs/view/1/",
      "https://linkedin.com.",
      "https://cn.linkedin.cn/",
      "https://lnkd.in/abc",
      "https://media.licdn.com/x.png",
      "https://app.joinhandshake.com/jobs/1",
      "https://app.joinhandshake.co.uk/",
      "https://hiring.cafe/viewjob/1",
      "https://www.hiringcafe.com/",
      "https://www.indeed.com/viewjob?jk=1",
      "https://uk.indeed.co.uk/",
      "https://br.indeed.com.br/",
      "https://de.indeed.de/",
      "https://smartapply.indeed.com/apply",
    ]) {
      expect(isPlatform(url), url).toBe(true);
    }
    for (const url of [
      "https://lockheedmartin.eightfold.ai/careers/apply",
      "https://boards.greenhouse.io/acme",
      "https://notlinkedin.com/",
      "https://myindeed.com/",
      "https://linkedin.com.evil.example/",
      "not a url",
    ]) {
      expect(isPlatform(url), url).toBe(false);
    }
  });
});
