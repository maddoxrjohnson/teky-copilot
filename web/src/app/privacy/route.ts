// Public through a Cloudflare Access bypass for this one path, so it carries its own styles and
// pulls nothing from /_next or the API.
const html = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Teky Copilot privacy policy</title>
<style>
  :root { color-scheme: light dark; }
  body { font: 16px/1.6 system-ui, sans-serif; max-width: 42rem; margin: 0 auto; padding: 2rem 1rem 4rem; }
  h1 { font-size: 1.75rem; margin-bottom: 0.25rem; }
  h2 { font-size: 1.2rem; margin-top: 2.25rem; }
  .meta { opacity: 0.7; margin-top: 0; }
  code { font: 0.9em ui-monospace, monospace; }
  li { margin: 0.3rem 0; }
</style>
</head>
<body>
<main>
<h1>Teky Copilot privacy policy</h1>
<p class="meta">Effective 2026-11-21</p>

<p>Teky Copilot is a Chrome extension that fills in the job application form you have open, using answers from your own Teky server. This page explains what the extension reads, stores and sends.</p>

<h2>What the extension reads</h2>
<p>The extension reads a page only when you click one of its buttons in the extension popup, and only in the tab you have open. It does this through Chrome's <code>activeTab</code> permission, so it has no access to any tab until you click, and it runs no code on pages in the background.</p>
<ul>
<li>When you ask it to fill an application, it reads the form on that page: each field's label, type, options, help text and the value already in it, plus the page's address and title.</li>
<li>When you use "Send this job to Teky", it reads the job's title, company, location and description from the listing, the type of its apply button, and the page's address.</li>
<li>When you insert an outreach draft, it looks at the note or message box you opened and its heading, to check the box is for the right person.</li>
</ul>
<p>It does not read the rest of the page, your browsing history, or tabs you have not opened it on.</p>

<h2>What the extension stores</h2>
<p>These are kept in Chrome's extension storage (<code>chrome.storage</code>) on your computer:</p>
<ul>
<li>Local storage: <code>baseUrl</code> (the address of your Teky server), <code>token</code> (the pairing token that lets the extension call your server), and <code>accessId</code> and <code>accessSecret</code> (a Cloudflare Access service token, only if your server sits behind Cloudflare Access).</li>
<li>Session storage, which Chrome clears when the browser closes: for a few minutes after you send a job, the tab it came from and that job's id, so the Apply page LinkedIn opens in a new tab can be tied to it.</li>
</ul>
<p>You paste these in once as a connection code from your Teky dashboard. Removing the extension deletes them.</p>

<h2>Where data is sent</h2>
<p>The extension sends data only to the Teky server you paired it with, at the address in <code>baseUrl</code>: the form fields, page details and job details described above, and your reports that you submitted an application or sent a message. It refuses to call any other address. It has no analytics, no telemetry, no advertising and no crash reporting, and it makes no other network requests.</p>

<h2>Job sites</h2>
<p>On LinkedIn, Indeed, Handshake and Hiring Cafe the extension only types into fields. It does not choose dropdown options or tick boxes there; those are left to you. On other sites, its only clicks are on radio buttons, checkboxes and dropdown choices, as you would make them. On every site it reads the page only as described above: when you click, and only the form, listing or message box in front of you. It never clicks an Apply, Next, Submit or Send button.</p>

<h2>What it never does</h2>
<ul>
<li>It never submits a form or sends a message. You review what it filled in and press Submit or Send yourself.</li>
<li>It does not sell or share data with third parties. The only recipient is your own Teky server.</li>
<li>It loads no remote code. All of its code ships inside the extension.</li>
</ul>

<h2>The Teky server you pair with</h2>
<p>Teky is self-hosted: each Teky server holds one person's data and is run by that person or by someone they trust to run it, and the extension has no other account or server behind it. That server stores your profile, resume, job listings and applications. To draft answers to form questions it can send the question, the job text and relevant parts of your profile to a language model provider (Anthropic's Claude API). What your server does with data is governed by how it is run and by that provider's terms; the extension itself is not involved.</p>

<h2>Changes and contact</h2>
<p>If this policy changes, the effective date above changes with it. For questions, use the contact email on the Chrome Web Store listing for Teky Copilot.</p>
</main>
</body>
</html>
`;

export function GET() {
  return new Response(html, { headers: { "content-type": "text/html; charset=utf-8" } });
}
